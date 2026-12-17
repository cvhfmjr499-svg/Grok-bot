#!/usr/bin/env python3
"""
Grok Bot - Paper-Trading-Bot fuer Solana-Memecoins.

5 Agenten in einer Pipeline:
  Scout   -> findet neue Tokens (DexScreener: neueste Profile + Boosts)
  Analyst -> filtert nach Liquiditaet, Alter, Volumen, Kaeuferdruck + RugCheck
  Sniper  -> kauft (mit Spielgeld) inkl. simulierter Slippage und Gebuehren
  Risk    -> ueberwacht offene Positionen: Stop-Loss, Trailing-Stop, Take-Profit
  Banker  -> verkauft, verbucht Gewinn/Verlust

Es wird KEIN echtes Geld bewegt und keine Wallet benoetigt.
Start:  python3 bot.py            -> Dashboard auf http://localhost:8080
"""
import argparse
from datetime import datetime
import base64
import gzip
import json
import os
import re
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
LAB_PATH = os.path.join(HERE, "lab.json")  # Frisch-Labor: beobachtete Coins (bleibt bei einem Neustart erhalten)
STATIC_DIR = os.path.join(HERE, "static")

DEX = "https://api.dexscreener.com"
GECKO_BASE = "https://api.geckoterminal.com/api/v2/networks/"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/{}?contract_addresses={}"
# DexScreener-chainId -> GoPlus-Chain-ID (EVM); Solana nutzt RugCheck
CHAIN_NAMES = {"solana": "Solana", "bsc": "BNB Chain", "base": "Base", "robinhood": "Robinhood", "ethereum": "Ethereum",
               "monad": "Monad", "hyperevm": "Hyperliquid", "arbitrum": "Arbitrum", "polygon": "Polygon", "avalanche": "Avalanche"}
GOPLUS_CHAIN = {"bsc": "56", "base": "8453", "robinhood": "4663", "ethereum": "1", "arbitrum": "42161", "polygon": "137", "avalanche": "43114"}
QUOTE_SYMBOLS = {"WETH", "ETH", "WBNB", "BNB", "USDC", "USDT", "DAI", "USD1", "CBBTC", "WBTC", "SOL", "WSOL", "USDE"}
JUP = "https://lite-api.jup.ag/tokens/v2"
# Jupiter-Listen: (Pfad, Abfrage alle x Sekunden, Quellen-Name)
JUP_LISTS = [("/toptrending/1h?limit=100", 120, "JUP-Trend"), ("/toporganicscore/1h?limit=100", 120, "JUP-Organic"),
             ("/toptraded/1h?limit=100", 180, "JUP-Traded"), ("/recent?limit=100", 90, "JUP-Neu"),
             ("/toptrending/24h?limit=100", 600, "JUP-Trend24h"), ("/toporganicscore/24h?limit=100", 600, "JUP-Organic24h")]
# Solana-Launchpads, deren aktivste Pools der Scout reihum bei GeckoTerminal abfragt
LAUNCHPADS_BY_CHAIN = {
    "solana": [
        ("pump-fun", "Pump.fun"), ("pumpswap", "PumpSwap"), ("stonkfun", "StonkFun"),
        ("letsbonk-fun", "LetsBonk"), ("bags-fm", "Bags"), ("raydium-launchlab", "LaunchLab"),
        ("meteora-dbc", "Meteora DBC (Believe/Bags/Jup Studio)"), ("moonshot", "Moonshot"),
        ("boop-fun", "Boop"), ("moonit", "Moonit"), ("heaven", "Heaven"), ("daos-fun", "Daos.fun"),
        ("wavebreak", "Wavebreak"), ("token-mill", "Token Mill"), ("memefun", "Meme.fun"),
        ("meteora-damm-v2", "Meteora DAMM v2"), ("clanker-solana", "Clanker (Solana)"),
    ],
    "bsc": [("four-meme", "Four.meme"), ("tiktokfun", "TikTokFun")],
    "base": [("uniswap-v4-base", "Uniswap v4 (Zora/Clanker)"), ("bankr", "Bankr"), ("virtuals-base", "Virtuals"),
             ("o1-launchpad", "o1 Launchpad"), ("memebox-base", "Memebox")],
    "robinhood": [("pons-v2", "Pons"), ("uniswap-v4-robinhood", "Uniswap v4 (Pools.trade/Flap)")],
}


# FOMO-App: alle Trades werden von dieser FOMO-Wallet mitsigniert (laut Bitquery, on-chain geprueft).
# Die Nutzer-Wallet ist der zweite Signer der Transaktion.
WSOL = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
FOMO_SIGNER = "AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN51"


def rpc_call(url, method, params, timeout=20):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "grokbot-paper/1.0",
                                                         "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode())


class MiniWebSocket:
    """Minimaler WebSocket-Client (nur Standardbibliothek, laeuft auch in a-Shell); nutzt HTTPS_PROXY falls gesetzt."""

    def __init__(self, host, path, timeout=120):
        px = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if px:
            u = urllib.parse.urlparse(px)
            raw = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
            hdr = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
            if u.username:
                cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
                hdr += "Proxy-Authorization: Basic " + base64.b64encode(cred.encode()).decode() + "\r\n"
            raw.sendall((hdr + "\r\n").encode())
            if b" 200" not in raw.recv(4096).split(b"\r\n")[0]:
                raise ConnectionError("Proxy-Tunnel abgelehnt")
        else:
            raw = socket.create_connection((host, 443), timeout=timeout)
        cafile = os.environ.get("SSL_CERT_FILE")
        ctx = ssl.create_default_context(cafile=cafile if cafile and os.path.exists(cafile) else None)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket-Handshake abgebrochen")
            resp += chunk
        if b" 101" not in resp.split(b"\r\n")[0]:
            raise ConnectionError(resp.split(b"\r\n")[0].decode(errors="replace"))
        self.buf = resp.split(b"\r\n\r\n", 1)[1]

    def _send(self, opcode, data):
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def send_json(self, obj):
        self._send(1, json.dumps(obj).encode())

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("Verbindung geschlossen")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_json(self):
        while True:
            h = self._read(2)
            op, n = h[0] & 0x0F, h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            data = self._read(n)
            if op == 9:
                self._send(10, data)  # Ping -> Pong
            elif op == 8:
                raise ConnectionError("Server hat geschlossen")
            elif op == 1:
                return json.loads(data)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


_BLACKLISTS = {}
_BL_LOCK = threading.Lock()


def dev_blacklist(path):
    """Wallets von Coin-Erstellern, deren Coins schon einmal gerugt haben. Datei wird zwischen Bots geteilt."""
    with _BL_LOCK:
        if path not in _BLACKLISTS:
            data = {}
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            _BLACKLISTS[path] = data
        return _BLACKLISTS[path]


def dev_blacklist_add(path, wallet, entry):
    with _BL_LOCK:
        data = _BLACKLISTS.setdefault(path, {})
        if wallet in data:
            return False
        data[wallet] = entry
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
        return True


def downsample(points, n):
    """Hoechstens n Punkte, letzter Punkt immer dabei."""
    if len(points) <= n:
        return points
    step = len(points) / n
    out = [points[int(i * step)] for i in range(n)]
    out[-1] = points[-1]
    return out


def kill_label(reason):
    """Ablehnungsgrund ohne konkrete Zahlen, z. B. 'schon gepumpt (+58% 5m)' -> 'schon gepumpt'."""
    r = re.sub(r"\(.*?\)", "", reason)
    r = re.sub(r"\$[\d,.]+", "", r)
    r = re.sub(r"(?<![\w-])[+-]?[\d.,]+%?(?![\w])", "", r)
    return re.sub(r"\s+", " ", r).strip(" :")


def launchpad_of(token, dex_id):
    """Grobe Zuordnung zum Launchpad ueber Adress-Endung bzw. DEX."""
    if token.endswith("pump"):
        return "Pump.fun"
    if token.endswith("bonk"):
        return "LetsBonk"
    return {"pumpfun": "Pump.fun", "pumpswap": "Pump.fun"}.get(dex_id or "", dex_id or "?")
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report"
# Stablecoins / wrapped SOL nie als "Memecoin" behandeln
IGNORE_TOKENS = {
    "So11111111111111111111111111111111111111112",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
}


def now():
    return time.time()


def http_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "grokbot-paper/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


_GECKO_LOCK = threading.Lock()
_GECKO_LAST = [0.0]


def gecko_json(url, gap_s=2.2):
    """GeckoTerminal erlaubt ca. 30 Abfragen pro Minute -> alle Abfragen (Scout + Chart-Check) nacheinander mit Abstand."""
    with _GECKO_LOCK:
        wait = _GECKO_LAST[0] + gap_s - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            return http_json(url)
        finally:
            _GECKO_LAST[0] = time.time()


def pool_depth(pair):
    """Tiefe des Pools, die sich durch Kaeufe/Verkaeufe NICHT aendert, nur wenn Liquiditaet abgezogen wird (echter Rug).
    Konstant-Produkt-Pool: sqrt(Coin-Menge x SOL-Menge) bleibt bei jedem Trade gleich. Faellt der Kurs, weil ein grosser
    Trader und seine Copytrader verkaufen, sinkt zwar die Liquiditaet in $, die Tiefe aber nicht."""
    lq = pair.get("liquidity") or {}
    base, quote = fnum(lq.get("base")), fnum(lq.get("quote"))
    if base > 0 and quote > 0:
        return (base * quote) ** 0.5
    price = fnum(pair.get("priceUsd"))
    return fnum(lq.get("usd")) / price ** 0.5 if price > 0 else 0  # Naeherung, falls Mengen fehlen


def chart_stats(candles):
    """Kompletter Chart seit Start: candles = [[ts, open, high, low, close, volume], ...] (Reihenfolge egal).
    -> Abstand zum Allzeithoch, groesster Absturz in einer Kerze (+ wann), aktuelles Volumen im Vergleich zum Maximum."""
    c = sorted(x for x in candles if fnum(x[4]) > 0)
    if len(c) < 4:
        return None
    t0 = c[0][0]
    body = [x for x in c if x[0] >= t0 + 1800] or c  # Start-Spike der ersten 30 min zaehlt nicht als Hoch
    ath = max(fnum(x[2]) for x in body)
    last = fnum(c[-1][4])
    crash, crash_ts = 0.0, None
    for prev, cur in zip(c, c[1:]):
        d = (fnum(cur[3]) / fnum(prev[4]) - 1) * 100 if fnum(prev[4]) > 0 else 0
        if d < crash:
            crash, crash_ts = d, cur[0]
    vmax = max(fnum(x[5]) for x in c)
    vnow = sum(fnum(x[5]) for x in c[-4:]) / 4
    return {"from_ath_pct": round((last / ath - 1) * 100, 1) if ath else 0, "worst_candle_pct": round(crash, 1),
            "worst_candle_ts": crash_ts, "vol_vs_max_pct": round(vnow / vmax * 100, 1) if vmax else 0,
            "hours": round((c[-1][0] - t0) / 3600, 1), "candles": len(c)}


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


class Bot:
    @property
    def cash(self):
        return self.wallet["cash"]

    @cash.setter
    def cash(self, v):
        self.wallet["cash"] = v

    def __init__(self, cfg, state_path=STATE_PATH, name=""):
        self.wallet = {"cash": 0.0}  # bei mehreren Chains teilen sich alle Bots eine Kasse (join_chain)
        self.family = [self]
        self.cfg = cfg
        self.state_path = state_path
        self.name = name
        self.lock = threading.RLock()
        self.save_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.activity = deque(maxlen=200)
        self.first_seen = {}      # token -> erstmals gesehen (ts)
        self.next_check = {}      # token -> fruehestens wieder pruefen (ts)
        self.watch = {}           # token -> beobachten bis (ts), auch wenn keine Quelle ihn mehr listet
        self.gecko_next = {}      # GeckoTerminal-Pfad -> naechste Abfrage (ts)
        self.gecko_warned = 0
        self.launchpad_idx = 0
        self.chain = cfg.get("chain", "solana")
        self.gecko = GECKO_BASE + self.chain
        self.launchpads = LAUNCHPADS_BY_CHAIN.get(self.chain, [])
        self.goplus_cache = {}      # token -> (ts, ergebnis)
        self.creators = {}          # token -> Dev-Wallet (aus Live-Stream, RugCheck oder GoPlus)
        self.rug_alarm = {}         # token -> Grund (vom Rug-Waechter gesetzt, Risk verkauft)
        self.rugwatch_next = {}     # token -> naechster RugCheck-Nachtest (ts)
        self.liq_hist = {}          # token -> [(ts, liq)] aus den Analysen (fuer langsam schrumpfende Liquiditaet)
        self.blacklist_path = cfg.get("dev_blacklist_file") or os.path.join(HERE, "dev_blacklist.json")
        self.blacklist = dev_blacklist(self.blacklist_path)
        self.token_losses = {}      # token -> Anzahl Verlust-Trades
        self.run_started = now()
        self.run_seen = 0           # in diesem Lauf gesehene Coins (fuer Scans/Minute)
        self.jup_next = {}          # Jupiter-Pfad -> naechste Abfrage (ts)
        self.organic = {}           # mint -> {"ts", "score", "label", "top_holders"} von Jupiter
        self.fomo_events = deque()  # (ts, mint, wallet, +1 Kauf / -1 Verkauf)
        self.fomo_last_sig = None
        self.fomo_stats = {"tx_seen": 0, "tx_parsed": 0, "wallets": set()}
        self.fomo_checked = {}      # mint -> zuletzt wegen FOMO-Signal geprueft (ts)
        self.pf_hot = []            # Pump.fun "Heiss": gerade meistgekaufte Coins (hot_loop)
        self.pf_hot_view = []       # fuer die Seite: [symbol, mint, Volumen 5 min, Kaeufe 5 min, MCap, an der Boerse?]
        self.pf_checked = {}
        self.pf_dead = set()        # Pump.fun-Coins ohne Handel -> nicht mehr abfragen
        self.jup_price_next, self.jup_prices, self.jup_prices_at = 0, {}, 0
        self.ww_last_sig, self.ww_trades = {}, []  # beobachtete Trader-Wallets
        self.symbols = {}           # mint -> Symbol (fuers Dashboard)
        self.source = {}          # token -> Quelle, ueber die der Scout ihn gefunden hat
        self.cooldown = {}        # token -> nicht vor ts erneut kaufen
        self.rug_cache = {}       # token -> (ts, ergebnis)
        self.analyst_view = None  # zuletzt gepruefter Kandidat fuers Dashboard
        self.stats = {"scanned": 0, "unique": 0, "analyzed": 0, "passed": 0, "rejected": 0,
                      "kills": {}, "stream_new": 0, "stream_grad": 0}
        self.last_msg = {}        # agent -> letzte Meldung fuers Dashboard
        self.errors = 0
        self.started_at = now()
        self.cash = cfg["start_balance_usd"]
        self.positions = {}       # token -> dict
        self.closed = []          # abgeschlossene Trades
        self.equity_history = []  # [ts, equity], fein: letzte 2 h
        self.equity_long = []  # [ts, equity], alle 5 min, 60 Tage
        self.learned = {}  # Lehren aus Neustarts: gesperrte Quellen, Runden
        self.chart_cache = {}  # Pool -> (Zeit, chart_stats)
        self.chart_exit = {}  # Token -> Verkaufsgrund aus dem Chart-Check gehaltener Coins
        self.early = {}  # Mint -> (Zeit, Sniper/Bundler/Dev-Anteile) aus der Solana-RPC
        self.sig_cursor = {}  # Mint -> aelteste schon gelesene Signatur (Suche nach dem Start ueber mehrere Checks)
        self.create_sig = {}  # Pump.fun-Mint -> [Signatur der Erstellung, Zeit] aus dem Live-Stream
        self.manual_chains = []  # weitere Chains nur fuer Kaeufe von Hand (z. B. base, ethereum), werden beim Start wieder angelegt
        self.load_state()
        if not self.learned and cfg.get("auto_restart", {}).get("initial_blocked"):
            # Lehren aus frueheren Runden (von Hand eingetragen) fuer den ersten Lauf uebernehmen
            ib = cfg["auto_restart"]["initial_blocked"]
            self.learned = {"blocked": {so: cfg["auto_restart"].get("block_rounds", 2) for so in ib}, "blocked_sources": sorted(ib)}
            self.log("system", "Gesperrte Quellen aus frueheren Runden: " + ", ".join(ib), "warn")
        self.lab_load() if self.chain == "solana" else None

    # ---------- Persistenz ----------
    def load_state(self):
        if not os.path.exists(self.state_path):
            self.log("system", f"Neuer Lauf - Startkapital ${self.cash:,.2f} (Spielgeld)")
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                s = json.load(f)
            self.cash = s["cash"]
            self.wallet["vault"] = s.get("vault", 0.0)
            self.wallet["vault_log"] = s.get("vault_log") or []
            self.wallet["deposits"] = s.get("deposits") or self.wallet.get("deposits") or []
            self.positions = s["positions"]
            for pos in self.positions.values():
                if not pos.get("ladder2"):  # alte Leiter ohne +20%-Stufe: erledigte Stufen eins weiter schieben
                    n = pos.get("partial_level", 1 if pos.get("partial_done") else 0)
                    pos["partial_level"] = n + 1 if n >= 1 else 0
                    pos["ladder2"] = True
            self.closed = s["closed"]
            self.equity_history = s.get("equity_history", [])[-4000:]
            self.equity_long = s.get("equity_long") or downsample(self.equity_history, 200)
            self.ww_trades = s.get("wallet_trades") or []
            self.ww_last_sig = s.get("wallet_last_sig") or {}
            for m, ts in (s.get("pf_track") or {}).items():  # Pump.fun-Coins der letzten Stunden weiter verfolgen
                self.first_seen.setdefault(m, ts)
                self.source.setdefault(m, "PP-Neu")
            self.cooldown = s.get("cooldown", {})
            self.token_losses = s.get("token_losses", {})
            self.started_at = s.get("started_at", self.started_at)
            self.learned = s.get("learned") or {}
            self.manual_chains = s.get("manual_chains") or []
            self.create_sig = {m: v for m, v in (s.get("create_sig") or {}).items() if now() - v[1] < 8 * 3600}
            self.cfg["start_balance_usd"] = s.get("start_balance_usd", self.cfg["start_balance_usd"])
            self.log("system", f"Stand geladen: {len(self.positions)} offen, {len(self.closed)} Trades")
        except Exception as e:
            self.log("system", f"state.json unlesbar ({e}) - starte neu")

    def save_state(self):
        with self.lock:
            s = {
                "cash": self.cash, "vault": self.vault, "vault_log": self.wallet.get("vault_log", [])[-500:], "deposits": self.wallet.get("deposits", []), "positions": self.positions, "closed": self.closed[-1000:],
                "equity_history": self.equity_history[-4000:], "equity_long": self.equity_long, "cooldown": self.cooldown,
                "wallet_trades": self.ww_trades[-200:], "wallet_last_sig": self.ww_last_sig,
                "pf_track": {m: ts for m, ts in self.first_seen.items() if now() - ts <= 6 * 3600 and m not in self.pf_dead
                             and str(self.source.get(m, "")).startswith(("PP", "PF"))},
                "token_losses": self.token_losses,
                "started_at": self.started_at, "start_balance_usd": self.cfg["start_balance_usd"],
                "learned": self.learned,
                "create_sig": {m: v for m, v in self.create_sig.items() if now() - v[1] < 8 * 3600},
                "manual_chains": [b.chain for b in self.family if b.cfg.get("manual_only")] if self is self.family[0] else [],
            }
        # mehrere Threads speichern -> eigene Zwischendatei je Thread und nacheinander ersetzen (sonst FileNotFoundError)
        with self.save_lock:
            tmp = f"{self.state_path}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(s, f)
            os.replace(tmp, self.state_path)

    # ---------- Hilfen ----------
    def log(self, agent, msg, kind="info"):
        entry = {"ts": now(), "agent": agent, "msg": (f"[{self.name}] " if self.name else "") + msg, "kind": kind}
        with self.lock:
            self.activity.appendleft(entry)
            self.last_msg[agent] = entry
        print(f"[{time.strftime('%H:%M:%S')}] {self.name + ' ' if self.name else ''}{agent:<8} {msg}", flush=True)

    def equity(self):
        with self.lock:
            return self.cash + self.vault + sum(p["qty"] * p["last_price"] for bot in self.family for p in bot.positions.values())

    @property
    def vault(self):
        """Tresor: Gewinne aus Verkaeufen werden hier zur Seite gelegt und nie wieder zum Traden benutzt."""
        return self.wallet.get("vault", 0.0)

    def trade_equity(self):
        """Geld, mit dem getradet wird (Kontostand ohne Tresor)."""
        return self.equity() - self.vault

    def stash(self, pnl, pos, token):
        """Gewinn eines Verkaufs in den Tresor legen (mit gehaltenem self.lock aufrufen)."""
        if pnl <= 0 or not self.cfg.get("vault", {}).get("enabled", True):
            return
        keep = pnl * (1 - self.cfg.get("vault", {}).get("back_to_cash_pct", 20) / 100)  # 20 % bleiben zum Traden im Cash
        self.cash -= keep
        self.wallet["vault"] = self.vault + keep
        log = self.wallet.setdefault("vault_log", [])
        log.append([now(), pos.get("symbol", "?"), round(keep, 2), token, self.chain])
        del log[:-500]

    def join_chain(self, sub):
        """Weitere Chain (z. B. Robinhood) in denselben Bot: gleiche Kasse, gleiches Lock, gleicher Stopp, eine Seite."""
        sub.wallet, sub.lock, sub.stop_event = self.wallet, self.lock, self.stop_event
        self.family.append(sub)
        sub.family = self.family

    def jupiter_prices(self, tokens):
        """Aktuelle Preise von Jupiter (Solana), hoechstens alle 3 s, bei Rate-Limit 30 s Pause. -> {mint: usd}"""
        c = self.cfg.get("jupiter", {})
        if self.chain != "solana" or not c.get("enabled", True) or not c.get("live_prices", True) or not tokens:
            return {}
        if c.get("live_loop", True) or now() < self.jup_price_next:  # live_price_loop holt die Kurse schon jede Sekunde
            return self.jup_prices if now() - self.jup_prices_at < 10 else {}
        self.jup_price_next = now() + c.get("price_interval_s", 3)
        out = {}
        try:
            for i in range(0, len(tokens), 50):
                d = http_json("https://lite-api.jup.ag/price/v3?ids=" + ",".join(tokens[i:i + 50]), timeout=5) or {}
                out.update({m: fnum(v.get("usdPrice")) for m, v in d.items() if isinstance(v, dict) and fnum(v.get("usdPrice")) > 0})
        except urllib.error.HTTPError as e:
            if e.code == 429:
                self.jup_price_next = now() + 30
            return {}
        except Exception:
            return {}
        self.jup_prices, self.jup_prices_at = out, now()
        return out

    def fetch_pairs(self, tokens):
        """Beste Pair (hoechste Liquiditaet) je Token, in 30er-Paketen."""
        best = {}
        tokens = list(tokens)
        for i in range(0, len(tokens), 30):
            chunk = tokens[i:i + 30]
            by_lower = {t.lower(): t for t in chunk}
            try:
                pairs = http_json(f"{DEX}/tokens/v1/{self.chain}/{','.join(chunk)}")
            except Exception as e:
                self.errors += 1
                self.log("system", f"DexScreener-Fehler: {e}", "error")
                continue
            for p in pairs or []:
                if p.get("chainId") != self.chain:
                    continue
                addr = by_lower.get((p.get("baseToken", {}).get("address") or "").lower())
                if not addr:
                    continue
                liq = fnum((p.get("liquidity") or {}).get("usd"))
                if addr not in best or liq > fnum((best[addr].get("liquidity") or {}).get("usd")):
                    best[addr] = p
        return best

    def fetch_by_pair(self, pair_addrs):
        """Kurs genau der Pools, in denen gekauft wurde (verhindert Fake-Spruenge durch Pool-Wechsel)."""
        out = {}
        addrs = [a for a in dict.fromkeys(pair_addrs) if a]
        for i in range(0, len(addrs), 30):
            try:
                d = http_json(f"{DEX}/latest/dex/pairs/{self.chain}/{','.join(addrs[i:i + 30])}")
            except Exception as e:
                self.errors += 1
                self.log("system", f"DexScreener-Fehler: {e}", "error")
                continue
            for p in (d.get("pairs") or ([d["pair"]] if d.get("pair") else [])):
                out[p.get("pairAddress")] = p
        return out

    # ---------- Agent 1: Scout ----------
    def gecko_tokens(self, path, every_s):
        """Basis-Tokens aus GeckoTerminal-Pools; sparsam abfragen (strenges Rate-Limit)."""
        if now() < self.gecko_next.get(path, 0):
            return []
        try:
            data = gecko_json(self.gecko + path).get("data", [])
            self.gecko_next[path] = now() + every_s
        except urllib.error.HTTPError as e:
            self.gecko_next[path] = now() + (30 if e.code == 429 else every_s)
            if now() - self.gecko_warned > 300:  # hoechstens alle 5 min melden
                self.gecko_warned = now()
                self.log("scout", f"GeckoTerminal: {'Rate-Limit erreicht' if e.code == 429 else f'Fehler {e.code}'} - neuer Versuch gleich", "warn")
            return []
        except Exception:
            self.gecko_next[path] = now() + every_s
            return []
        out = []
        for pool in data:
            tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
            if tid.startswith(self.chain + "_"):
                out.append(tid[len(self.chain) + 1:])
        return out

    def scout(self):
        found = {}
        for path, label in (("/token-profiles/latest/v1", "DS-Profil"), ("/token-boosts/latest/v1", "DS-Boost"),
                            ("/token-boosts/top/v1", "DS-TopBoost"), ("/community-takeovers/latest/v1", "DS-CTO")):
            try:
                for item in http_json(DEX + path) or []:
                    if item.get("chainId") == self.chain and item.get("tokenAddress"):
                        found.setdefault(item["tokenAddress"], label)
            except Exception as e:
                self.errors += 1
                self.log("scout", f"Quelle {path} nicht erreichbar: {e}", "error")
        gt_lists = [("/new_pools?page=1", 60, "GT-Neu"), ("/trending_pools?page=1&duration=1h", 300, "GT-Trend")]
        gt_lists += [(f"/new_pools?page={n}", 120, "GT-Neu") for n in range(2, self.cfg.get("gecko_new_pages", 1) + 1)]
        for path, every, label in gt_lists:
            for a in self.gecko_tokens(path, every):
                found.setdefault(a, label)
        if self.chain == "solana" and self.cfg.get("jupiter", {}).get("enabled", True):
            # pro Durchlauf hoechstens eine Jupiter-Liste (Rate-Limit), bei 429 eine Minute Pause
            for path, every, label in JUP_LISTS:
                if now() < self.jup_next.get(path, 0):
                    continue
                try:
                    for tok in http_json(JUP + path) or []:
                        mint = tok.get("id")
                        if mint and (tok.get("mcap") or 0) < self.cfg["analyst"].get("max_mcap_usd", 2e7) * 2:
                            found.setdefault(mint, label)
                            self.remember_organic(tok)
                    self.jup_next[path] = now() + every
                except urllib.error.HTTPError as e:
                    self.jup_next[path] = now() + 60
                    if e.code != 429:
                        self.log("scout", f"Jupiter {label}: Fehler {e.code}", "warn")
                except Exception as e:
                    self.jup_next[path] = now() + 60
                    self.log("scout", f"Jupiter {label} nicht erreichbar: {e}", "warn")
                break
        # pro Durchlauf hoechstens ein Launchpad abfragen (GeckoTerminal-Limit schonen)
        for _ in range(len(self.launchpads)):
            dex, name = self.launchpads[self.launchpad_idx % len(self.launchpads)]
            path = f"/dexes/{dex}/pools?page=1"
            if now() < self.gecko_next.get(path, 0):
                self.launchpad_idx += 1
                continue
            for a in self.gecko_tokens(path, 480):
                found.setdefault(a, name)
            self.launchpad_idx += 1
            break

        t = now()
        # Beobachtungsliste: z. B. "zu junge" Tokens, auch wenn keine Quelle sie mehr listet
        for a, until in list(self.watch.items()):
            if t > until:
                del self.watch[a]
            else:
                found.setdefault(a, "Watchlist")

        fomo_cfg = self.cfg.get("fomo", {})
        if fomo_cfg.get("enabled"):
            for a, buyers, _ in self.fomo_hot():
                if buyers >= fomo_cfg.get("min_wallets", 3) and t - self.fomo_checked.get(a, 0) > 120:
                    found[a] = "FOMO"
                    self.fomo_checked[a] = t
                    self.next_check[a] = 0  # FOMO-Signal ist neu -> sofort pruefen

        # Pump.fun "Heiss": die Coins mit den meisten Kaeufen/Volumen gerade (hot_loop) jede Minute sofort pruefen
        for a in list(self.pf_hot):
            if t - self.pf_checked.get(a, 0) >= 60:
                found[a] = "PF-Heiss"
                self.pf_checked[a] = t
                self.next_check[a] = 0

        new, again = [], []
        for a in found:
            if a in IGNORE_TOKENS or a in self.positions or t < self.next_check.get(a, 0):
                continue
            (again if a in self.first_seen else new).append(a)
            if a not in self.first_seen:
                self.run_seen += 1
            if found[a] != "Watchlist":
                self.source[a] = found[a]
            self.first_seen.setdefault(a, t)
            self.next_check[a] = t + 300  # Standard; der Analyst setzt je nach Ergebnis neu
        if len(self.next_check) > 20000:  # Speicher begrenzen
            for a in [a for a, ts in self.next_check.items() if ts < t - 86400]:
                self.next_check.pop(a, None)
                self.first_seen.pop(a, None)
        with self.lock:
            self.stats["scanned"] += len(new) + len(again)
            self.stats["unique"] = len(self.first_seen)
        if new or again:
            srcs = {}
            for a in new:
                srcs[found[a]] = srcs.get(found[a], 0) + 1
            src_txt = ", ".join(f"{k} {v}" for k, v in srcs.items())
            self.log("scout", f"{len(new)} neue Coins" + (f" ({src_txt})" if src_txt else "") + f", {len(again)} erneut geprueft")
        return new + again

    def remember_organic(self, tok):
        a, s24, s1 = tok.get("audit") or {}, tok.get("stats24h") or {}, tok.get("stats1h") or {}
        try:
            created = datetime.fromisoformat(str(tok.get("createdAt")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            created = None
        self.organic[tok["id"]] = {"ts": now(), "score": fnum(tok.get("organicScore")),
                                   "label": tok.get("organicScoreLabel"),
                                   "top_holders": fnum(a.get("topHoldersPercentage"), None),
                                   # fuer die Comeback-Suche (Coins wie $GTA6)
                                   "holders": fnum(tok.get("holderCount")), "holder_change_24h": fnum(s24.get("holderChange")),
                                   "liq_change_24h": fnum(s24.get("liquidityChange")), "price_change_24h": fnum(s24.get("priceChange")),
                                   "net_buyers_1h": fnum(s1.get("numNetBuyers")), "created": created,
                                   "safe_auth": bool(a.get("mintAuthorityDisabled") and a.get("freezeAuthorityDisabled"))}

    def fetch_organic(self, tokens):
        """Organic Score (echter vs. Bot-Handel) von Jupiter, bis zu 100 Coins pro Abfrage, 10 min Cache."""
        todo = [t for t in tokens if now() - self.organic.get(t, {}).get("ts", 0) > 600]
        for i in range(0, len(todo), 100):
            try:
                for tok in http_json(f"{JUP}/search?query={','.join(todo[i:i + 100])}") or []:
                    if tok.get("id"):
                        self.remember_organic(tok)
            except urllib.error.HTTPError as e:
                if e.code == 429:  # beim naechsten Durchlauf erneut versuchen
                    return
                self.log("analyst", f"Jupiter Organic Score: Fehler {e.code}", "warn")
            except Exception as e:
                self.log("analyst", f"Jupiter Organic Score nicht abrufbar: {e}", "warn")
            time.sleep(1)

    # ---------- Agent 2: Analyst ----------
    def rugcheck(self, token):
        cached = self.rug_cache.get(token)
        if cached and now() - cached[0] < 1800:
            return cached[1]
        try:
            res = http_json(RUGCHECK.format(token), timeout=10)
        except Exception:
            res = None
        self.rug_cache[token] = (now(), res)
        time.sleep(0.4)  # RugCheck nicht ueberlasten
        return res

    def creator_of(self, token):
        if token in self.creators:
            return self.creators[token]
        dev = None
        if self.chain == "solana":
            rc = self.rugcheck(token)
            dev = (rc or {}).get("creator")
        else:
            g = self.goplus(token) or {}
            dev = g.get("creator_address") or g.get("owner_address")
            if dev and dev.lower() in ("0x0000000000000000000000000000000000000000", "0x000000000000000000000000000000000000dead"):
                dev = None
        if dev:
            self.creators[token] = dev
        return dev

    def goplus(self, token):
        cached = self.goplus_cache.get(token)
        if cached and now() - cached[0] < 1800:
            return cached[1]
        try:
            d = http_json(GOPLUS.format(GOPLUS_CHAIN[self.chain], token), timeout=12)
            res = (d.get("result") or {}).get(token.lower())
        except Exception:
            res = None
        self.goplus_cache[token] = (now(), res)
        time.sleep(1)  # kostenloses Limit schonen
        return res

    def goplus_check(self, token, c):
        """Sicherheits-Check fuer EVM-Chains (BNB, Base, Robinhood): Honeypot, Steuern, Sperren, Halter, LP-Lock."""
        g = self.goplus(token)
        if not g:
            return False, "Sicherheitscheck (GoPlus) nicht verfuegbar", {"recheck_min": 10}
        flag = lambda k: str(g.get(k, "0")) == "1"
        if flag("is_honeypot") or flag("cannot_sell_all"):
            return False, "Honeypot (nicht verkaufbar)", {}
        for k, txt in (("owner_change_balance", "Owner kann Guthaben aendern"), ("hidden_owner", "versteckter Owner"),
                       ("transfer_pausable", "Handel pausierbar"), ("is_blacklisted", "Blacklist-Funktion")):
            if flag(k):
                return False, txt, {}
        tax = max(fnum(g.get("buy_tax")), fnum(g.get("sell_tax"))) * 100
        if tax > c.get("max_tax_pct", 10):
            return False, f"Steuer {tax:.0f}% zu hoch", {}
        holders = [h for h in g.get("holders") or [] if str(h.get("is_locked")) != "1"]
        top10 = sum(fnum(h.get("percent")) for h in holders[:10]) * 100
        lp = g.get("lp_holders") or []
        lp_total = sum(fnum(h.get("percent")) for h in lp)
        lp_locked = 100 * sum(fnum(h.get("percent")) for h in lp if str(h.get("is_locked")) == "1") / lp_total if lp_total else 0
        extra = {"top10_pct": top10, "lp_locked": lp_locked, "tax_pct": tax}
        if lp_locked < c.get("min_lp_locked_pct", 0):
            return False, f"LP nur {lp_locked:.0f}% gesperrt", dict(extra, recheck_min=60)
        return True, "ok", extra

    def chart_watch_loop(self):
        """Gehaltene Coins alle 30 min mit dem kompletten Chart pruefen (eigener Thread, GeckoTerminal ist langsam).
        Rug-Kerze (-90 % in einer Kerze) -> sofort raus und Dev sperren. Toter Coin -> raus, aber nur wenn er im Minus ist."""
        while not self.stop_event.is_set():
            c = self.cfg["analyst"]
            if c.get("chart_check", True) and self.cfg["risk"].get("chart_watch_minutes", 30):
                with self.lock:
                    due = [(t, p.get("pair"), p["symbol"]) for t, p in self.positions.items()
                           if now() - p.get("chart_checked_at", 0) >= self.cfg["risk"].get("chart_watch_minutes", 30) * 60]
                for token, pool, sym in due:
                    if self.stop_event.is_set() or not pool:
                        break
                    ok, reason, st = self.chart_check({"pairAddress": pool}, c)
                    with self.lock:
                        pos = self.positions.get(token)
                        if not pos:
                            continue
                        if ok is None and reason == "Chart nicht abrufbar":
                            continue  # spaeter nochmal
                        pos["chart_checked_at"] = now()
                        if st:
                            pos.setdefault("info", {})["chart"] = st
                        if ok is False:
                            losing = pos["last_price"] < pos["entry_price"]
                            if reason.startswith("Rug im Chart"):
                                self.rug_alarm.setdefault(token, reason)
                            elif losing:
                                self.chart_exit[token] = f"Chart-Check: {reason}"
                            else:
                                self.log("risk", f"${sym}: {reason}, aber im Plus -> gehalten", "info")
            self.stop_event.wait(60)

    def chart_check(self, pair, c):
        """Kompletten Chart pruefen (15-min-Kerzen seit Start, bei jungen Coins 1-min-Kerzen).
        -> (ok, Grund, Werte). Rug-Muster: Absturz-Kerze, toter Coin weit unter dem Hoch ohne Volumen."""
        pool = pair.get("pairAddress")
        hit = self.chart_cache.get(pool)
        if hit and now() - hit[0] < 600:
            st = hit[1]
        else:
            st = None
            try:
                for agg, unit in ((15, "minute"), (1, "minute")):
                    url = f"{self.gecko}/pools/{pool}/ohlcv/{unit}?aggregate={agg}&limit=1000&currency=usd"
                    for attempt in range(3):  # Rate-Limit (429): kurz warten und nochmal
                        try:
                            raw = gecko_json(url)
                            break
                        except urllib.error.HTTPError as e:
                            if e.code != 429 or attempt == 2:
                                raise
                            time.sleep(4 * (attempt + 1))
                    st = chart_stats(raw["data"]["attributes"]["ohlcv_list"])
                    if st and st["hours"] >= 3:
                        break  # genug Verlauf; sonst junge Coins mit 1-min-Kerzen genauer ansehen
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    return None, "Chart nicht abrufbar", {}
                st = None  # GeckoTerminal kennt den Pool (noch) nicht
            except Exception:
                return None, "Chart nicht abrufbar", {}
            self.chart_cache[pool] = (now(), st)
        if not st:
            return None, "Chart noch zu kurz", {}
        if c.get("max_candle_crash_pct") and st["worst_candle_pct"] <= -c["max_candle_crash_pct"]:
            when = time.strftime("%d.%m. %H:%M", time.localtime(st["worst_candle_ts"])) if st["worst_candle_ts"] else "?"
            return False, f"Rug im Chart: Kerze mit {st['worst_candle_pct']:.0f}% am {when}", st
        if c.get("max_below_ath_pct") and st["from_ath_pct"] <= -c["max_below_ath_pct"]:
            return False, f"toter Coin: {st['from_ath_pct']:.0f}% unter dem Hoch", st
        if c.get("dead_volume_any_pct") and st["vol_vs_max_pct"] < c["dead_volume_any_pct"] and st["hours"] >= 2:
            return False, f"toter Coin: Volumen nur {st['vol_vs_max_pct']:.1f}% vom Maximum", st
        if (c.get("dead_below_ath_pct") and st["from_ath_pct"] <= -c["dead_below_ath_pct"]
                and st["vol_vs_max_pct"] < c.get("dead_volume_pct", 2.5)):
            return False, f"toter Coin: {st['from_ath_pct']:.0f}% unter dem Hoch, Volumen nur {st['vol_vs_max_pct']:.1f}% vom Maximum", st
        return True, "Chart ok", st

    def comeback_candidate(self, token, c):
        """Coin wie $GTA6: aelter, grosse wachsende Community, echter Handel, sicherer Vertrag, steigt gerade stark.
        Nur Zahlen von Jupiter, ohne Abfrage. Der Chart wird danach in comeback_chart geprueft."""
        cb = c.get("comeback", {})
        j = self.organic.get(token) or {}
        if not cb.get("enabled") or not j.get("created"):
            return False
        age_d = (now() - j["created"]) / 86400
        return (cb.get("min_age_days", 2) <= age_d <= cb.get("max_age_days", 365)
                and j.get("holders", 0) >= cb.get("min_holders", 3000)
                and j.get("holder_change_24h", 0) >= cb.get("min_holder_change_pct", 10)
                and j.get("score", 0) >= cb.get("min_organic_score", 60)
                and j.get("price_change_24h", 0) >= cb.get("min_price_change_24h_pct", 20)
                and j.get("liq_change_24h", 0) > 0 and j.get("net_buyers_1h", 0) > 0 and j.get("safe_auth")
                and (j.get("top_holders") if j.get("top_holders") is not None else 100) <= cb.get("max_top10_pct", 25))

    def comeback_chart(self, pair, c):
        """Tageschart: Ausbruch nahe am Allzeithoch, Volumen springt an, hoehere Tiefs. -> (ok, Grund, Werte)"""
        cb = c.get("comeback", {})
        pool = pair.get("pairAddress")
        hit = self.chart_cache.get(("day", pool))
        if hit and now() - hit[0] < 1800:
            days = hit[1]
        else:
            try:
                days = sorted(gecko_json(f"{self.gecko}/pools/{pool}/ohlcv/day?limit=120&currency=usd")["data"]["attributes"]["ohlcv_list"])
            except Exception:
                return None, "Tageschart nicht abrufbar", {}
            self.chart_cache[("day", pool)] = (now(), days)
        if len(days) < 5:
            return False, "Comeback: zu wenig Tageskerzen", {}
        ath = max(fnum(d[2]) for d in days)
        price = fnum(pair.get("priceUsd")) or fnum(days[-1][4])
        prev = sum(fnum(d[5]) for d in days[-4:-1]) / 3
        jump = fnum((pair.get("volume") or {}).get("h24")) / prev if prev > 0 else 99
        lows = [fnum(d[3]) for d in days[-6:]]
        higher = sum(1 for x, y in zip(lows, lows[1:]) if y >= x * 0.97)
        st = {"from_ath_pct": round((price / ath - 1) * 100, 1) if ath else 0, "volume_jump": round(jump, 1), "higher_lows": higher, "days": len(days)}
        if st["from_ath_pct"] < -cb.get("max_below_ath_pct", 15):
            return False, f"Comeback: noch {st['from_ath_pct']:.0f}% unter dem Hoch (kein Ausbruch)", st
        if jump < cb.get("min_volume_jump", 1.5):
            return False, f"Comeback: Volumen nur {jump:.1f}x der Vortage", st
        if higher < cb.get("min_higher_lows", 3):
            return False, f"Comeback: kein Aufwaertstrend (nur {higher}/5 hoehere Tiefs)", st
        return True, "Comeback-Ausbruch", st

    @staticmethod
    def avg_trade_usd(pair):
        """Durchschnittliche Tradegroesse der letzten Stunde -> (Dollar pro Trade, Anzahl Trades)."""
        tx = (pair.get("txns") or {}).get("h1") or {}
        n = fnum(tx.get("buys")) + fnum(tx.get("sells"))
        return fnum((pair.get("volume") or {}).get("h1")) / max(n, 1), n

    def copycat_of(self, pair):
        """Gleicher Name/Ticker wie ein gemeldeter Rug (z. B. zweiter $USDF nach dem USDF-Rug) -> Ticker des Rugs."""
        norm = lambda x: re.sub(r"[^A-Z0-9]", "", (x or "").upper())
        sym, name = norm(pair["baseToken"].get("symbol")), norm(pair["baseToken"].get("name"))
        token = pair["baseToken"]["address"]
        for b in list(self.blacklist.values()):
            if b.get("token") == token:
                continue
            if sym and len(sym) >= 3 and norm(b.get("symbol")) == sym:
                return b.get("symbol")
            if name and len(name) >= 6 and norm(b.get("name")) == name:
                return b.get("symbol")
        return None

    @property
    def last_exit(self):
        """Token -> Zeit des letzten kompletten Verkaufs."""
        if getattr(self, "_last_exit_n", -1) != len(self.closed):
            self._last_exit = {}
            for t in self.closed:
                if not t.get("partial"):
                    self._last_exit[t["token"]] = max(self._last_exit.get(t["token"], 0), t.get("closed_at", 0))
            self._last_exit_n = len(self.closed)
        return self._last_exit

    def analyze(self, pair):
        c = self.cfg["analyst"]
        liq = fnum((pair.get("liquidity") or {}).get("usd"))
        mcap = fnum(pair.get("marketCap") or pair.get("fdv"))
        vol_h1 = fnum((pair.get("volume") or {}).get("h1"))
        tx_h1 = (pair.get("txns") or {}).get("h1") or {}
        buys, sells = fnum(tx_h1.get("buys")), fnum(tx_h1.get("sells"))
        ch = pair.get("priceChange") or {}
        ch_m5, ch_h1 = fnum(ch.get("m5")), fnum(ch.get("h1"))
        created = fnum(pair.get("pairCreatedAt")) / 1000
        age_min = (now() - created) / 60 if created else 0
        price = fnum(pair.get("priceUsd"))

        young_wait = max(c["min_age_minutes"] - age_min, 1)
        # (ok, Grund, in wie vielen Minuten erneut pruefen)
        vol_h24 = fnum((pair.get("volume") or {}).get("h24"))
        token = pair["baseToken"]["address"]
        tx_h6 = (pair.get("txns") or {}).get("h6") or {}
        buys6, sells6 = fnum(tx_h6.get("buys")), fnum(tx_h6.get("sells"))
        depth = pool_depth(pair)
        lh = self.liq_hist.setdefault(token, [])
        lh.append((now(), depth))
        del lh[:-30]
        past = [l for ts, l in lh if now() - 5400 <= ts < now() - 600]
        shrink = (1 - depth / max(past)) * 100 if past and max(past) > 0 and depth > 0 else 0  # Liquiditaet abgezogen
        ch_h6, ch_h24 = fnum(ch.get("h6")), fnum(ch.get("h24"))
        avg_trade, tx_n = self.avg_trade_usd(pair)
        tx5 = (pair.get("txns") or {}).get("m5") or {}
        tx_m5 = fnum(tx5.get("buys")) + fnum(tx5.get("sells"))
        vol_m5 = fnum((pair.get("volume") or {}).get("m5"))
        avg_hour = vol_h24 / min(24, max(age_min / 60, 1))
        vol_trend = max(vol_h1, vol_m5 * 12) / avg_hour if avg_hour > 0 else 1  # laeuft gerade wieder an -> zaehlt auch
        copycat = self.copycat_of(pair) if c.get("block_copycats", True) else None
        comeback = self.comeback_candidate(token, c)
        max_age_min = c.get("comeback", {}).get("max_age_days", 365) * 1440 if comeback else c["max_age_hours"] * 60
        checks = [
            ((pair["baseToken"].get("symbol") or "").upper() not in QUOTE_SYMBOLS, "Basis-Token (kein Memecoin)", 10080),
            (self.token_losses.get(token, 0) < c.get("max_losses_per_token", 99), "zu viele Verluste mit diesem Coin", 10080),
            # nicht denselben Coin kurz nach dem Verkauf wieder kaufen (nach einem grossen Lauf = Kauf am Top)
            (not c.get("rebuy_block_hours") or now() - self.last_exit.get(token, 0) >= c["rebuy_block_hours"] * 3600,
             f"vor kurzem schon gehandelt (Wiederkauf erst nach {c.get('rebuy_block_hours')} h)", 60),
            (price > 0, "kein Preis", 10),
            (liq >= c["min_liquidity_usd"], f"Liquiditaet ${liq:,.0f} zu gering", 15),
            (liq <= c["max_liquidity_usd"], "zu gross/kein Memecoin", 1440),
            (age_min >= c["min_age_minutes"], f"zu jung ({age_min:.0f} min)", young_wait),
            (age_min <= max_age_min, "zu alt", 10080 if not c.get("comeback", {}).get("enabled") else 60),
            (vol_h1 >= c["min_volume_h1_usd"], f"Volumen 1h ${vol_h1:,.0f} zu gering", 10),
            (vol_h24 >= c.get("min_volume_h24_usd", 0), f"Volumen 24h unter ${c.get('min_volume_h24_usd', 0):,.0f}", 15),
            (c["min_mcap_usd"] <= mcap <= c["max_mcap_usd"], f"MCap ${mcap:,.0f} ausserhalb", 15),
            (buys >= c["min_buys_h1"], f"nur {buys:.0f} Kaeufe/1h", 10),
            (sells == 0 or buys / sells >= c["min_buy_sell_ratio_h1"], f"zu wenig Kaeufer ({buys / max(sells, 1):.1f} Kaeufer pro Verkaeufer)", 10),
            (not c.get("max_sell_buy_ratio_h1") or sells <= c["max_sell_buy_ratio_h1"] * max(buys, 1),
             f"starker Verkaufsdruck ({sells:.0f} Verkaeufe vs. {buys:.0f} Kaeufe/1h)", 15),
            (not c.get("max_sell_buy_ratio_h6") or sells6 <= c["max_sell_buy_ratio_h6"] * max(buys6, 1),
             f"Slow-Rug: langsamer Abverkauf ({sells6:.0f} Verkaeufe vs. {buys6:.0f} Kaeufe/6h)", 30),
            (not c.get("max_liq_shrink_pct_90m") or shrink < c["max_liq_shrink_pct_90m"],
             f"Rug: Liquiditaet abgezogen (Pool -{shrink:.0f}% in 90 min)", 30),
            (ch_h1 >= c["min_change_h1_pct"], f"faellt ({ch_h1:+.0f}% 1h)", 10),
            (ch_m5 <= c["max_change_m5_pct"], f"schon gepumpt ({ch_m5:+.0f}% 5m)", 10),
            (ch_h1 <= c["max_change_h1_pct"], f"schon gepumpt ({ch_h1:+.0f}% 1h)", 10),
            # schon gerugt: Kurs in 6 h / 24 h abgestuerzt, die letzte Stunde sieht nur nach Erholung aus (z. B. $USDF -99 %)
            (not c.get("max_crash_h6_pct") or ch_h6 > -c["max_crash_h6_pct"], f"schon gerugt ({ch_h6:+.0f}% 6h)", 1440),
            (not c.get("max_crash_h24_pct") or ch_h24 > -c["max_crash_h24_pct"], f"schon gerugt ({ch_h24:+.0f}% 24h)", 1440),
            # Fake-Handel: tausende Mini-Trades von Bots (USDF: 1-4 $ pro Trade, echte Coins 20-100 $)
            (not c.get("min_avg_trade_usd") or tx_n < 300 or avg_trade >= c["min_avg_trade_usd"],
             f"Fake-Handel (nur ${avg_trade:.1f} pro Trade bei {tx_n:.0f} Trades/1h)", 360),
            (not copycat, f"Nachahmer von gemeldetem Rug ${copycat}", 10080),
            # toter Coin: gerade handelt kaum jemand / Volumen stirbt (aktuelle Stunde < 30 % einer normalen Stunde)
            (tx_m5 >= c.get("min_trades_m5", 0), f"toter Coin: nur {tx_m5:.0f} Trades in 5 min", 15),
            (not c.get("min_volume_trend") or age_min < 120 or vol_trend >= c["min_volume_trend"],
             f"toter Coin: Volumen stirbt (aktuelle Stunde {vol_trend:.0%} einer normalen Stunde)", 30),
        ]
        for ok, reason, recheck in checks:
            if not ok:
                return False, reason, {"recheck_min": recheck, "young": reason.startswith("zu jung")}

        allowed = c.get("allowed_sources")
        if allowed and self.source.get(token) not in allowed:
            return False, "nicht aus erlaubter Quelle", {"recheck_min": 30}
        info = {"liq": liq, "mcap": mcap, "age_min": age_min, "ch_h1": ch_h1, "buys_h1": buys, "sells_h1": sells}
        org = self.organic.get(pair["baseToken"]["address"])
        if org:
            info["organic"] = org["score"]
        if c.get("min_organic_score", 0) > 0:
            if not org:
                return False, "kein Organic Score", dict(info, recheck_min=10)
            if org["score"] < c["min_organic_score"]:
                return False, f"Organic Score {org['score']:.0f} zu niedrig (Bot-Handel?)", dict(info, recheck_min=15)
        if org and org.get("top_holders") is not None:
            info["top10_pct"] = org["top_holders"]
        if c.get("use_dev_blacklist", True) and self.blacklist:
            dev = self.creator_of(token)
            if dev and dev in self.blacklist:
                b = self.blacklist[dev]
                return False, f"Dev-Wallet auf Blacklist (frueher Rug: ${b.get('symbol', '?')})", dict(info, recheck_min=10080)
        if self.chain != "solana" and c.get("use_goplus", True):
            ok, reason, extra = self.goplus_check(token, c)
            info.update(extra)
            if not ok:
                return False, reason, dict(info, recheck_min=extra.get("recheck_min", 360))
        if info.get("top10_pct") is not None and info["top10_pct"] > c.get("max_top10_pct", 100):
            return False, f"Top-10-Halter {info['top10_pct']:.0f}% (> {c.get('max_top10_pct')}%)", dict(info, recheck_min=60)
        if self.chain == "solana" and c["use_rugcheck"]:
            rc = self.rugcheck(pair["baseToken"]["address"])
            if rc is None:
                return False, "RugCheck nicht verfuegbar", dict(info, recheck_min=5)
            score = fnum(rc.get("score_normalised"), 100)
            dangers = [r.get("name") for r in rc.get("risks") or [] if r.get("level") == "danger"]
            if rc.get("rugged"):
                dangers.insert(0, "als gerugt markiert")
            if "lpLockedPct" in rc:
                lp = fnum(rc.get("lpLockedPct"))
            else:  # voller Bericht: gesperrter Anteil der Liquiditaet ueber alle Pools (wie RugCheck-Zusammenfassung)
                lps = [m.get("lp") or {} for m in rc.get("markets") or []]
                total = sum(fnum(x.get("baseUSD")) + fnum(x.get("quoteUSD")) for x in lps)
                lp = 100 * sum(fnum(x.get("lpLockedUSD")) for x in lps) / total if total else 0
            if rc.get("creator"):
                self.creators[token] = rc["creator"]
            supply = fnum((rc.get("token") or {}).get("supply"))
            insider = 100 * sum(fnum(n.get("currentHolding")) for n in rc.get("insiderNetworks") or []) / supply if supply else 0
            info["insider_pct"] = insider
            if c.get("max_insider_pct") and insider > c["max_insider_pct"]:
                return False, f"Insider-Netzwerke halten {insider:.0f}% (Soft-Rug-Gefahr)", dict(info, recheck_min=360)
            info.update({"rug_score": score, "lp_locked": lp})
            if c["reject_danger_risks"] and dangers:
                return False, f"RugCheck: {dangers[0]}", dict(info, recheck_min=360)
            if score > c["max_rugcheck_score_normalised"]:
                return False, f"RugCheck-Score {score:.0f} zu hoch", dict(info, recheck_min=360)
            if lp < (c.get("comeback", {}).get("min_lp_locked_pct", 0) if comeback else c["min_lp_locked_pct"]):
                return False, f"LP nur {lp:.0f}% gesperrt", dict(info, recheck_min=60)
        if comeback:
            ok, reason, st = self.comeback_chart(pair, c)
            info["comeback"] = st
            if ok is None:
                return False, reason, dict(info, recheck_min=5)
            if not ok:
                return False, reason, dict(info, recheck_min=30)
            self.source[token] = "Comeback"
        if c.get("chart_check", True):
            ok, reason, st = self.chart_check(pair, c)
            if st:
                info["chart"] = st
            if ok is None:
                # junge Coins hat GeckoTerminal oft noch nicht erfasst -> dann passen die Live-Rug-Waechter auf;
                # aeltere Coins ohne pruefbaren Chart werden nicht gekauft
                if not (reason == "Chart noch zu kurz" and age_min < c.get("chart_optional_below_min", 180)):
                    return False, reason, dict(info, recheck_min=2)
                info["chart_note"] = "Chart noch zu kurz"
            if not ok:
                return False, reason, dict(info, recheck_min=1440)
        return True, "alle Checks bestanden", info

    # ---------- Agent 3: Sniper ----------
    def slippage_pct(self, size_usd, liq_usd):
        # grobes Modell: Basis + Preiswirkung abhaengig von Ordergroesse/Liquiditaet
        return self.cfg["sniper"]["base_slippage_pct"] + 100 * size_usd / max(liq_usd, 1)

    def live_price(self, token):
        """Aktueller Preis von Jupiter (Solana), ohne Drossel - fuer den Kauf. 0 = unbekannt."""
        if self.chain != "solana" or not self.cfg.get("jupiter", {}).get("live_prices", True):
            return 0.0
        for i in range(3):  # beim Kauf wichtig: sonst wird zum (evtl. alten) DexScreener-Kurs gekauft
            try:
                d = http_json("https://lite-api.jup.ag/price/v3?ids=" + token, timeout=5) or {}
                px = fnum((d.get(token) or {}).get("usdPrice"))
                if px > 0:
                    return px
            except Exception:
                pass
            if self.stop_event.wait(0.7):
                break
        return fnum(self.jup_prices.get(token))

    def buy(self, pair, info):
        s = self.cfg["sniper"]
        token = pair["baseToken"]["address"]
        sym = pair["baseToken"].get("symbol", "?")
        # DexScreener-Preise sind oft 30-60 s alt: zum aktuellen Preis kaufen und nicht in einen laufenden Absturz hinein
        dex_price = fnum(pair["priceUsd"])
        jp = self.live_price(token)
        if jp and dex_price and jp < dex_price * (1 - s.get("max_live_price_drop_pct", 10) / 100) and not info.get("size_usd"):
            self.log("sniper", f"${sym} uebersprungen - faellt gerade (aktuell {(jp / dex_price - 1) * 100:.0f}% unter DexScreener)", "warn")
            with self.lock:
                self.next_check[token] = now() + 300
            return
        src0 = str(self.source.get(token, ""))
        if not info.get("size_usd") and src0 != "Von Hand" and not src0.startswith("Wallet "):
            why = self.holder_risk(token, info)  # Sniper/Bundler/Dev-Anteil (ausserhalb des Locks: RugCheck kann dauern)
            if why:
                self.log("analyst", f"${sym} nicht gekauft - {why}", "warn")
                with self.lock:
                    key = why.split(" (")[0].split(" halt")[0] + " zu viel"
                    self.stats["kills"][key] = self.stats["kills"].get(key, 0) + 1
                    # Start noch nicht gefunden: schon in 1 min weitersuchen, sonst 10 min Pause
                    self.next_check[token] = now() + (60 if "moeglich" in why and token in self.sig_cursor else 600)
                return
        with self.lock:
            add = token in self.positions  # Kauf von Hand auf einen offenen Coin: nachkaufen statt ignorieren
            if add and not info.get("size_usd"):
                return
            if not add and s.get("max_open_positions") and len(self.positions) >= s["max_open_positions"]:
                self.log("sniper", f"${sym} uebersprungen - max. {s['max_open_positions']} Positionen offen", "warn")
                return
            is_copy = str(self.source.get(token, "")).startswith("Wallet ") or self.source.get(token) == "Von Hand"
            if s.get("copy_only") and not is_copy:
                return  # Copy-Modus: nur kaufen, wenn die beobachtete Wallet kauft
            if now() < self.cooldown.get(token, 0) and not is_copy:
                return
            # Nachahmer-Coins: gleicher Name wie eine schon offene Position -> nicht kaufen
            if not add and any(p["symbol"].lower() == sym.lower() for p in self.positions.values()):
                self.log("sniper", f"${sym} uebersprungen - Coin mit gleichem Namen schon offen (Nachahmer?)", "warn")
                return
            # Aus Verlusten lernen: Quelle (FOMO, PF-Heiss, ...) mit schlechter Bilanz pausieren
            ls = s.get("learn_sources", {})
            src = self.source.get(token, "?")
            if src in self.learned.get("blocked_sources", []) and not is_copy:
                self.log("sniper", f"${sym} uebersprungen - Quelle {src} nach verlorener Runde gesperrt")
                return
            if ls.get("enabled") and not is_copy:
                # Lotterie-Quellen (Labor-Regel: wenige grosse Gewinner) mit eigenem, laengerem Fenster bewerten
                ov = (ls.get("per_source") or {}).get(src, {})
                full = [c for c in self.closed if c.get("source") == src and not c.get("partial")][-ov.get("window", ls.get("window", 15)):]
                if len(full) >= ov.get("min_trades", ls.get("min_trades", 6)):
                    keys = {(c["token"], c["opened_at"]) for c in full}
                    pnl = sum(c["pnl_usd"] for c in self.closed if (c["token"], c["opened_at"]) in keys)
                    wins = sum(1 for c in full if c["pnl_usd"] > 0)
                    if pnl < 0 and wins / len(full) < ov.get("min_win_rate", ls.get("min_win_rate", 0.4)):
                        self.log("sniper", f"${sym} uebersprungen - Quelle {src} pausiert (letzte {len(full)} Trades: {pnl:+.2f} $, {wins} Gewinner)", "warn")
                        return
            size = min(self.trade_equity() * s["position_pct_of_equity"] / 100, s["max_position_usd"], self.cash - 1)
            if info.get("size_usd"):
                size = min(info["size_usd"], self.cash - 1)  # Kauf von Hand: fester Betrag
            dip = s.get("dip_buy", {})
            if dip.get("enabled") and dip.get("reserve_pct"):
                # einen Teil des Geldes fuer Dip-Kaeufe offener Positionen frei halten
                size = min(size, self.cash - 1 - self.trade_equity() * dip["reserve_pct"] / 100)
            if size < s["min_position_usd"]:
                self.log("sniper", f"${sym} uebersprungen - zu wenig Cash", "warn")
                return
            liq = info["liq"]
            if s.get("max_pct_of_liq") and not info.get("size_usd"):
                size = min(size, liq * s["max_pct_of_liq"] / 100)  # grosser Einsatz in kleinem Pool -> zu viel Slippage
                if size < s["min_position_usd"]:
                    return
            price = jp if jp and jp < dex_price * 1.3 else dex_price  # aktueller Preis, wenn plausibel
            fill = price * (1 + self.slippage_pct(size, liq) / 100)
            fee = size * s["fee_pct_per_side"] / 100 + s["network_fee_usd"]
            qty = (size - fee) / fill
            self.cash -= size
            if add:
                o = self.positions[token]
                o["entry_price"] = (o["qty"] * o["entry_price"] + qty * fill) / (o["qty"] + qty)  # Durchschnittspreis
                o["qty"] += qty
                o["cost_usd"] += size
                o["adds"] = o.get("adds", 0) + 1
                o.setdefault("entry_hist", []).append([now(), fill])
                o.setdefault("events", []).append([now(), "Nachkauf", fill, size, qty])
                so = o.get("scale_out")
                if so and so.get("qty0"):
                    so["qty0"] += qty
                    so["sold_pct"] = round((1 - o["qty"] / so["qty0"]) * 100)
            ftp = self.cfg["risk"].get("fresh_take_profit", {})
            tp_pct = ftp.get("pct") if ftp.get("enabled") and info.get("age_min", 1e9) < ftp.get("max_age_min", 120) else None
            emc = (info.get("mcap") or 0) * price / dex_price if dex_price else info.get("mcap")  # Marktwert zum echten Kaufkurs
            if not add:
                self.positions[token] = {
                    "token": token, "symbol": sym, "name": pair["baseToken"].get("name", sym),
                    "pair": pair.get("pairAddress"), "url": pair.get("url"), "dex": pair.get("dexId"),
                    "opened_at": now(), "cost_usd": size, "qty": qty, "entry_price": fill,
                    "last_price": price, "peak_price": price, "entry_liq": liq, "last_liq": liq,
                    "entry_mcap": emc, "last_mcap": emc, "hist": [[now(), price]],
                    "mc_ratio": (info.get("mcap") or 0) / dex_price if dex_price and info.get("mcap") else None,
                    "entry_depth": pool_depth(pair) or None, "ladder2": True,
                    "first_entry_price": fill, "first_cost": size, "adds": 0,
                    "entry_hist": [[now(), fill]], "events": [[now(), "Kauf", fill, size, qty]],
                    "info": info, "source": self.source.get(token, "?"),
                    "launchpad": launchpad_of(token, pair.get("dexId")),
                }
                if tp_pct:
                    self.positions[token]["tp_pct"] = tp_pct
            self.cooldown[token] = now() + s["cooldown_minutes_per_token"] * 60
        self.log("sniper", f"{'NACHKAUF' if add else 'KAUF'} ${sym} fuer ${size:,.2f} bei MCap ${emc or 0:,.0f} (Liq ${liq:,.0f})", "buy")
        self.save_state()

    # ---------- Agent 4: Risk ----------
    def risk(self):
        forced = []  # eigene Kaeufe unter dem Stop (-50 %): nach der Schleife verkaufen
        with self.lock:
            tokens = list(self.positions)
        if tokens:
            with self.lock:
                pair_of = {t: self.positions[t].get("pair") for t in tokens if t in self.positions}
            by_pair = self.fetch_by_pair(pair_of.values())
            jup = self.jupiter_prices(tokens)  # Solana: Jupiter-Preis ist ca. 4x aktueller als DexScreener
            missing = [t for t, pa in pair_of.items() if pa not in by_pair]
            fallback = self.fetch_pairs(missing) if missing else {}  # nur fuer alte Positionen ohne Pool-Adresse
            r = self.cfg["risk"]
            rw = r.get("rugwatch", {})
            if rw.get("enabled") and self.chain == "solana":
                for token in tokens:
                    if now() < self.rugwatch_next.get(token, 0):
                        continue
                    self.rugwatch_next[token] = now() + rw.get("recheck_minutes", 10) * 60
                    self.rug_cache.pop(token, None)  # frischen Bericht holen
                    rc = self.rugcheck(token) or {}
                    supply = fnum((rc.get("token") or {}).get("supply"))
                    insider = 100 * sum(fnum(n.get("currentHolding")) for n in rc.get("insiderNetworks") or []) / supply if supply else 0
                    with self.lock:
                        pos = self.positions.get(token) or {}
                        before = pos.get("insider_pct")
                        if rc and supply:
                            pos["insider_pct"] = insider
                    if rc.get("rugged"):
                        self.rug_alarm[token] = "RugCheck meldet Rug"
                    elif insider > rw.get("max_insider_pct", 15):
                        self.rug_alarm[token] = f"Insider halten jetzt {insider:.0f}%"
                    elif before is not None and supply and before - insider >= rw.get("insider_dump_pts", 1.5):
                        self.rug_alarm[token] = f"Slow-Rug: Insider verkaufen ({before:.1f}% -> {insider:.1f}%)"
            if self.blacklist:  # Dev-Wallets offener Positionen kennen (ausserhalb des Locks, ggf. RugCheck/GoPlus)
                for token in tokens:
                    if token not in self.creators:
                        self.creator_of(token)
            for token in tokens:
                p = by_pair.get(pair_of.get(token)) or (fallback.get(token) if not pair_of.get(token) else None)
                with self.lock:
                    pos = self.positions.get(token)
                    if not pos:
                        continue
                    if p:
                        dex_price = raw_dex = fnum(p.get("priceUsd"), pos["last_price"])
                        if now() - pos.get("jup_at", 0) < 15 and not 0.7 < dex_price / max(pos["last_price"], 1e-30) < 1.3:
                            dex_price = pos["last_price"]  # DexScreener haengt fuer diesen Pool, Jupiter ist live
                        pos["dex_price"] = dex_price
                        jp = jup.get(token)
                        if now() - pos.get("jup_at", 0) >= 15:  # sonst setzt live_price_loop den Kurs: nur eine Quelle, kein Hin- und Herspringen
                            # Jupiter nur nutzen, wenn er zum Pool passt (gleicher Coin, kein Ausreisser > 30 %)
                            pos["last_price"] = jp if jp and 0.7 < jp / max(dex_price, 1e-30) < 1.3 else dex_price
                        pos["last_liq"] = fnum((p.get("liquidity") or {}).get("usd"), pos["last_liq"])
                        dep = pool_depth(p)
                        if dep > 0:
                            pos["last_depth"] = dep
                            pos.setdefault("entry_depth", dep)
                        pos["peak_price"] = max(pos["peak_price"], pos["last_price"])
                        mc_ = fnum(p.get("marketCap") or p.get("fdv"))
                        if mc_ > 0 and raw_dex > 0:
                            pos["mc_ratio"] = mc_ / raw_dex  # Umlaufmenge (stimmt auch, wenn der DexScreener-Kurs alt ist)
                        pos["last_mcap"] = pos["last_price"] * pos["mc_ratio"] if pos.get("mc_ratio") else (mc_ or pos.get("last_mcap") or 0)
                        m5 = (p.get("txns") or {}).get("m5") or {}
                        b5, s5 = fnum(m5.get("buys")), fnum(m5.get("sells"))
                        rw = r.get("rugwatch", {})
                        # Tiefe des Pools (sinkt nur, wenn Liquiditaet abgezogen wird, nicht durch Verkaeufe)
                        dh = pos.setdefault("depth_hist", [])
                        if pos.get("last_depth"):
                            dh.append([now(), pos["last_depth"]])
                            del dh[:-1500]
                        top10 = max((d for ts, d in dh if now() - ts <= 600), default=0)
                        top90 = max((d for ts, d in dh if now() - ts <= 5400), default=0)
                        cur_d = pos.get("last_depth") or 0
                        pulled10 = (1 - cur_d / top10) * 100 if top10 and cur_d else 0
                        pulled90 = (1 - cur_d / top90) * 100 if top90 and cur_d else 0
                        pos["lp_pulled10"] = pulled10  # fuer Stop-Loss-Bestaetigung (Pool noch voll da?)
                        # Viele Verkaeufe allein sind kein Rug (z. B. grosser Trader + Copytrader steigen aus).
                        # Nur zusammen mit abgezogener Liquiditaet ist es ein Rug.
                        if (rw.get("enabled") and s5 >= rw.get("min_sells_m5", 30) and s5 >= rw.get("sell_buy_ratio_m5", 5) * max(b5, 1)
                                and pulled10 >= rw.get("panic_lp_pull_pct", 8)):
                            self.rug_alarm.setdefault(token, f"{s5:.0f} Verkaeufe vs. {b5:.0f} Kaeufe in 5 min und Liquiditaet abgezogen (-{pulled10:.0f}%)")
                        dv = r.get("dead_volume_exit", {})
                        if dv.get("enabled"):
                            n5 = b5 + s5
                            v1h = fnum((p.get("volume") or {}).get("h1"))
                            if n5 <= dv.get("max_trades_m5", 3) and v1h < dv.get("max_volume_h1_usd", 3000):
                                pos.setdefault("dead_since", now())
                                if now() - pos["dead_since"] >= dv.get("minutes", 10) * 60 and token not in self.chart_exit:
                                    self.chart_exit[token] = (f"Toter Coin: kein Volumen mehr ({n5:.0f} Trades in 5 min, "
                                                              f"${v1h:,.0f} in 1 h, seit {dv.get('minutes', 10)} min)")
                            else:
                                pos.pop("dead_since", None)
                        avg_t, n_t = self.avg_trade_usd(p)
                        min_avg = self.cfg["analyst"].get("min_avg_trade_usd")
                        if rw.get("enabled") and min_avg and n_t >= 300 and avg_t < min_avg:
                            self.rug_alarm.setdefault(token, f"Fake-Handel (${avg_t:.1f} pro Trade bei {n_t:.0f} Trades/1h)")
                        if rw.get("enabled") and self.cfg["analyst"].get("block_copycats", True):
                            cc = self.copycat_of(p)
                            if cc:
                                self.rug_alarm.setdefault(token, f"Nachahmer von gemeldetem Rug ${cc}")
                        pos.pop("liq_hist", None)
                        if rw.get("enabled") and pulled90 >= rw.get("liq_drain_pct_90m", 15):
                            self.rug_alarm.setdefault(token, f"Slow-Rug: Liquiditaet abgezogen (Pool -{pulled90:.0f}% in 90 min)")
                        h = pos.setdefault("hist", [])
                        crash = rw.get("crash_pct_2m")
                        if rw.get("enabled") and crash and h:
                            top = max((v for ts, v in h[-240:] if now() - ts <= 120), default=0)
                            # nur mit abgezogener Liquiditaet: ein grosser Verkaeufer allein ist kein Rug (Docht, Kurs erholt sich oft)
                            if (top and pos["last_price"] <= top * (1 - crash / 100)
                                    and pulled10 >= rw.get("panic_lp_pull_pct", 8)):
                                self.rug_alarm.setdefault(token, f"Absturz {(pos['last_price'] / top - 1) * 100:.0f}% in 2 min (Rug-Kerze)")
                        if not h or now() - h[-1][0] >= 1:
                            h.append([now(), pos["last_price"]])
                        if len(h) > 3600:
                            old = h[:1800]
                            h[:1800] = old[::2]  # aeltere Haelfte ausduennen, juengste Stunde bleibt fein
                    so = pos.get("scale_out")
                    mo = {**self.cfg.get("manual_exit", {}), **(pos.get("exit_cfg") or {})}  # pro Coin anpassbar (z. B. Freefall langsamer)
                    if pos.get("source") == "Von Hand" and mo.get("enabled", True):
                        # eigene Kaeufe: ab +min_pnl_pct Teil fuer Teil Stuecke (15-30 %) verkaufen, unter -50 % alles
                        if so and so.get("manual"):
                            pass  # "Langsam" selbst angetippt -> so verkaufen, wie du es wolltest
                        elif not so or so.get("min_pnl") is None:
                            so = pos["scale_out"] = {"steps": (so or {}).get("steps", 10), "done": (so or {}).get("done", 0), "next": 0}
                        if not so.get("manual"):
                            so["min_pnl"], so["every_s"] = mo.get("min_pnl_pct", 20), mo.get("every_s", 150)
                            so.setdefault("qty0", pos["qty"] / max(1 - so.get("done", 0) / max(so.get("steps", 10), 1), 0.1))
                        pos["hold"] = True
                    if so and pos.get("source") == "Von Hand" and not mo.get("enabled", True) and not so.get("manual"):
                        pass  # eigene Kaeufe: nie selbst verkaufen (nur Verkaufen-/Langsam-Knopf)
                    elif so and so.get("min_pnl") is not None:
                        g = (pos["last_price"] / pos["entry_price"] - 1) * 100 if pos["entry_price"] else -100
                        if mo.get("mc_steps") and pos.get("entry_mcap") and pos.get("first_entry_price") and pos["qty"] > 0:
                            # Marktwert-Marken (z. B. Freefall 200k/300k/400k/500k): je Marke 35 % vom Gewinn verkaufen
                            mc_now = pos["last_price"] * pos["mc_ratio"] if pos.get("mc_ratio") else pos["entry_mcap"] * pos["last_price"] / pos["first_entry_price"]
                            done_mc = pos.setdefault("mc_done", [])
                            hit = [m for m in sorted(mo["mc_steps"]) if mc_now >= m and m not in done_mc]
                            if hit:
                                done_mc.append(hit[0])  # eine Marke pro Durchlauf, die naechste im naechsten
                                value = pos["qty"] * pos["last_price"]
                                profit = value - pos["cost_usd"]
                                if profit > 0:
                                    usd = profit * mo.get("mc_sell_profit_pct", 35) / 100
                                    pnl = self.sell_part(token, pos, min(usd / value, 1), f"Marktwert {hit[0] / 1000:,.0f}k erreicht: {mo.get('mc_sell_profit_pct', 35)}% vom Gewinn verkauft", f"{hit[0] / 1000:,.0f}k")
                                    if so.get("qty0"):
                                        so["sold_pct"] = round((1 - pos["qty"] / so["qty0"]) * 100)
                                    self.log("banker", f"MARKE ${pos['symbol']}: {hit[0] / 1000:,.0f}k Marktwert - fuer {usd:,.0f} $ verkauft ({pnl:+,.2f} $ Gewinn)", "win")
                        if g >= so["min_pnl"] - 1e-6 and now() >= so.get("next", 0) and pos["qty"] > 0:
                            lo_, hi_ = mo.get("piece_min_pct", 5), mo.get("piece_max_pct", 15)
                            f = min(max(lo_ + (g - so["min_pnl"]) * (hi_ - lo_) / max(mo.get("piece_max_at_pct", 100) - so["min_pnl"], 1), lo_), hi_) / 100
                            want = so["qty0"] * f
                            part = 1 if pos["qty"] - want < so["qty0"] * 0.03 else want / pos["qty"]
                            so["done"] = so.get("done", 0) + 1
                            so["next"] = now() + so["every_s"]
                            pnl = self.sell_part(token, pos, part, f"Gewinn mitnehmen bei {g:+.0f}%: {part * 100 if part >= 1 else f * 100:.0f}% verkauft", f"Stück {so['done']}")
                            so["sold_pct"] = round((1 - pos["qty"] / so["qty0"]) * 100) if part < 1 else 100
                            self.log("banker", f"TEILVERKAUF ${pos['symbol']} bei {g:+.0f}%: {f * 100:.0f}% der Position ({pnl:+,.2f} $), "
                                     f"insgesamt {so['sold_pct']}% verkauft" + (" - Position komplett verkauft" if part >= 1 else ""), "win" if pnl >= 0 else "loss")
                            if part >= 1:
                                self.positions.pop(token, None)
                                self.cooldown[token] = now() + 24 * 3600
                                continue
                    elif so and now() >= so.get("next", 0) and pos["qty"] > 0:
                        # Langsam verkaufen (Issue "LANGSAM <Adresse>"): gleich grosse Stuecke im festen Abstand
                        left = max(so["steps"] - so.get("done", 0), 1)
                        so["done"] = so.get("done", 0) + 1
                        so["next"] = now() + so["every_s"]
                        pnl = self.sell_part(token, pos, 1 / left, f"Langsam verkaufen {so['done']}/{so['steps']}", f"Stück {so['done']}")
                        self.log("banker", f"LANGSAM ${pos['symbol']}: Stueck {so['done']}/{so['steps']} verkauft ({pnl:+,.2f} $)"
                                 + ("" if left > 1 else " - Position komplett verkauft"), "win" if pnl >= 0 else "loss")
                        if left <= 1:
                            self.positions.pop(token, None)
                            self.cooldown[token] = now() + 24 * 3600
                            continue
                    if pos.get("hold") or (str(pos.get("source", "")).startswith("Wallet ") and self.cfg.get("watch_wallets", {}).get("mirror_exits")):
                        # Kauf von Hand: halten; nur wenn er tiefer als stop_loss_pct unter den Einstieg faellt (30 s lang), alles verkaufen
                        self.rug_alarm.pop(token, None)
                        self.chart_exit.pop(token, None)
                        sl = mo.get("stop_loss_pct") if pos.get("source") == "Von Hand" and mo.get("enabled", True) else None
                        g = (pos["last_price"] / pos["entry_price"] - 1) * 100 if pos.get("entry_price") else 0
                        if sl and g <= -sl:
                            since = pos.setdefault("below_stop_since", now())
                            if now() - since >= mo.get("stop_confirm_s", 30):
                                forced.append((token, f"Stop-Loss eigener Kauf {g:+.0f}% (Grenze -{sl:.0f}%)"))
                        else:
                            pos.pop("below_stop_since", None)
                        continue  # Copy-Position: nur verkaufen, wenn die beobachtete Wallet verkauft
                    pyr = self.cfg["sniper"].get("pyramid", {})
                    if p and pyr.get("enabled"):
                        self.pyramid_add(token, pos, pyr)
                    dip = self.cfg["sniper"].get("dip_buy", {})
                    if p and dip.get("enabled"):
                        self.dip_add(token, pos, dip, (p.get("txns") or {}).get("m5") or {})
                    run = r.get("runner", {})
                    if p and run.get("enabled") and run.get("dip_buy", True) and not pos.get("no_runner"):
                        self.runner_dip_add(token, pos, run, (p.get("txns") or {}).get("m5") or {})
                    ptp = r.get("partial_tp", {})
                    if p and ptp.get("enabled"):
                        self.partial_take_profit(token, pos, ptp)
                    price, entry, peak = pos["last_price"], pos["entry_price"], pos["peak_price"]
                    pnl = (price / entry - 1) * 100
                    peak_pnl = (peak / entry - 1) * 100
                    held_min = (now() - pos["opened_at"]) / 60
                    if pos.get("entry_depth") and pos.get("last_depth"):
                        liq_drop = (1 - pos["last_depth"] / pos["entry_depth"]) * 100  # abgezogene Liquiditaet seit Kauf
                    else:
                        liq_drop = 0
                    # nach dem ersten Teilgewinn enger absichern, damit vom Gewinn mehr uebrig bleibt
                    trail_dist = r["trailing_distance_pct"]
                    if r.get("trailing_distance_after_tp_pct") and (pos.get("partial_level", 0) >= 1 or pos.get("partial_done")):
                        trail_dist = r["trailing_distance_after_tp_pct"]
                    run = r.get("runner", {})
                    is_runner = run.get("enabled") and not pos.get("no_runner") and pos.get("partial_level", 0) >= run.get("after_tp_level", 2)
                    if is_runner:
                        trail_dist = run.get("trailing_pct", 30)  # Laeufer (z. B. $DUBBLE): mehr Luft lassen, laufen lassen
                        if pos.get("runner_trims", 0) >= run.get("max_trims", 2):
                            trail_dist = run.get("moonbag_trailing_pct", 50)  # letzter Rest (Moonbag) mit viel Luft
                    stop_now = r.get("grace", {}).get("stop_loss_pct", r["stop_loss_pct"]) if held_min < r.get("grace", {}).get("minutes", 0) else r["stop_loss_pct"]
                    if pnl > -(pos.get("stop_pct") or stop_now):
                        pos.pop("below_stop_since", None)  # wieder ueber dem Stop -> Bestaetigungs-Uhr zuruecksetzen
                    reason = None
                    dev = self.creators.get(token)
                    if dev and dev in self.blacklist:
                        reason = "Dev-Wallet auf Blacklist (Rug gemeldet)"
                    elif token in self.rug_alarm:
                        reason = f"Soft-Rug-Alarm: {self.rug_alarm.pop(token)} (Rug-Gefahr)"
                    elif liq_drop >= r["exit_if_liquidity_drops_pct"]:
                        reason = f"Liquiditaet abgezogen: Pool -{liq_drop:.0f}% seit Kauf (Rug-Gefahr)"
                    elif r.get("breakeven", {}).get("activate_pct") and peak_pnl >= r["breakeven"]["activate_pct"] and pnl <= r["breakeven"].get("lock_pct", 2):
                        # war schon deutlich im Plus -> nicht mehr ins Minus laufen lassen
                        reason = f"Break-even-Stop (Hoch {peak_pnl:+.0f}%, jetzt {pnl:+.0f}%)"
                    elif pnl <= -(pos.get("stop_pct") or (r.get("grace", {}).get("stop_loss_pct", r["stop_loss_pct"])
                                  if held_min < r.get("grace", {}).get("minutes", 0) else r["stop_loss_pct"])):
                        # Schonfrist: frische Kaeufe schwanken in den ersten Minuten stark -> weiterer Stop
                        reason = f"Stop-Loss {pnl:+.1f}%" + (" (Schonfrist)" if held_min < r.get("grace", {}).get("minutes", 0) else "")
                        # Pool noch voll da (keine Liquiditaet abgezogen) -> erst nach stop_confirm_s unter dem Stop verkaufen,
                        # damit ein kurzer Docht (grosser Verkaeufer) nicht am Tiefpunkt verkauft wird
                        confirm = r.get("stop_confirm_s", 0)
                        if confirm and pos.get("lp_pulled10", 0) < r.get("rugwatch", {}).get("panic_lp_pull_pct", 8):
                            since = pos.setdefault("below_stop_since", now())
                            if now() - since < confirm:
                                reason = None
                            else:
                                reason += f" (bestaetigt nach {confirm:.0f} s)"
                    elif pos.get("tp_pct") and not pos.get("tp_done") and peak_pnl >= pos["tp_pct"]:
                        # frische Coins (VIBESCHOOL, Doggie, vibecat): Fake-Treppe hoch, dann Abverkauf in einem Schritt ->
                        # bei +X % den Grossteil sichern, Rest mit Trailing-Stop weiterlaufen lassen
                        part = self.cfg["risk"].get("fresh_take_profit", {}).get("sell_pct", 75) / 100
                        pnl_part = self.sell_part(token, pos, part, f"Frisch-Take-Profit: {part * 100:.0f}% verkauft bei {pnl:+.0f}% (Rest laeuft weiter)", "Frisch-TP")
                        self.log("banker", f"FRISCH-TP ${pos['symbol']}: {part * 100:.0f}% verkauft bei {pnl:+.0f}% ({pnl_part:+,.2f} $), Rest laeuft mit Trailing-Stop", "win")
                        pos["tp_done"] = True
                        pos["no_runner"] = True  # Rest nicht mehr aufstocken
                        reason = None
                    elif r.get("take_profit_pct") and pnl >= r["take_profit_pct"]:
                        reason = f"Take-Profit {pnl:+.1f}%"
                    elif token in self.chart_exit:
                        reason = self.chart_exit.pop(token)
                    elif peak_pnl >= r["trailing_activate_pct"] and price <= peak * (1 - trail_dist / 100):
                        reason = f"Trailing-Stop (Hoch {peak_pnl:+.0f}%, jetzt {pnl:+.0f}%, Abstand {trail_dist:.0f}%)"
                        if is_runner and pos.get("runner_trims", 0) < run.get("max_trims", 2):
                            # Laeufer nicht komplett schliessen, nur weil der Chart gerade schwach aussieht: Teil verkaufen
                            k = pos.get("runner_trims", 0) + 1
                            part = run.get("trim_pct", 50) / 100
                            pnl_part = self.sell_part(token, pos, part, f"Laeufer-Teilverkauf {k}: {part * 100:.0f}% bei {pnl:+.0f}% (Hoch {peak_pnl:+.0f}%)", f"Teil {k}")
                            self.log("banker", f"LAEUFER ${pos['symbol']}: {part * 100:.0f}% verkauft bei {pnl:+.0f}% ({pnl_part:+,.2f} $), Rest laeuft weiter", "win")
                            pos["runner_trims"] = k
                            pos["peak_price"] = price  # Trailing ab hier neu messen
                            reason = None
                    elif pos.get("max_hold_min") and held_min >= pos["max_hold_min"]:
                        reason = f"Labor-Zeitlimit {pos['max_hold_min']:.0f} min ({pnl:+.0f}%)"
                    elif r.get("max_hold_minutes") and held_min >= r["max_hold_minutes"] and (pnl < 0 or not r.get("hold_only_if_losing")):
                        reason = f"Haltezeit {held_min:.0f} min abgelaufen"
                if reason:
                    self.sell(token, reason)
        for token, why in forced:
            self.sell(token, why)
        self.record_equity()
        self.auto_restart_check()

    def auto_restart_check(self):
        """Faellt der Kontostand unter auto_restart.below_usd: alles verkaufen, aus der Runde lernen und mit dem
        Startkapital neu beginnen. Gelernt wird pro Quelle: wer in der Runde Geld verloren hat, wird fuer die
        naechsten Runden gesperrt (bis sie in einer Runde wieder entsperrt wird, weil nichts anderes mehr uebrig ist)."""
        ar = self.cfg.get("auto_restart", {})
        if not ar.get("enabled") or self.trade_equity() >= ar.get("below_usd", 0):
            return  # Tresor zaehlt nicht: neu gestartet wird, wenn das Trading-Geld unter die Grenze faellt
        eq_end = self.trade_equity()
        for token in list(self.positions):
            self.sell(token, "Neustart: Kontostand unter der Grenze")
        with self.lock:
            coins = {}
            for c in self.closed:
                k = (c["token"], c.get("opened_at"))
                coins.setdefault(k, [c.get("source", "?"), 0.0])[1] += c["pnl_usd"]
            src = {}
            for so, pnl in coins.values():
                v = src.setdefault(so, [0, 0.0, 0])
                v[0] += 1; v[1] += pnl; v[2] += pnl > 0
            reasons = {}
            for c in self.closed:
                r = re.split(r"[ :(]", c.get("reason", "?"))[0]
                reasons[r] = reasons.get(r, 0.0) + c["pnl_usd"]
            # Sperre gilt fuer block_rounds Runden, danach bekommt die Quelle eine neue Chance (sonst koennte sie sich nie beweisen)
            left = {so: k - 1 for so, k in (self.learned.get("blocked") or {}).items() if k > 1}
            new_block = [so for so, (n, pnl, w) in src.items() if n >= ar.get("min_coins", 5) and pnl < 0
                         and not so.startswith("Wallet ")]
            for so in new_block:
                left[so] = ar.get("block_rounds", 2)
            keep = [so for so, (n, pnl, w) in src.items() if pnl > 0 and so in left]
            for so in keep:
                left.pop(so, None)
            self.learned["blocked"] = left
            blocked = set(left)
            rnd = {"ended_at": now(), "started_at": self.started_at, "end_equity": round(eq_end, 2), "trades": len(self.closed),
                   "sources": {so: [n, round(pnl, 2), w] for so, (n, pnl, w) in src.items()},
                   "worst_exits": sorted(((r, round(v, 2)) for r, v in reasons.items()), key=lambda x: x[1])[:5],
                   "blocked_after": sorted(blocked)}
            self.learned.setdefault("rounds", []).append(rnd)
            self.learned["blocked_sources"] = sorted(blocked)
            self.cash = self.cfg["start_balance_usd"]
            self.wallet["deposits"] = []  # neue Runde: Startkapital wieder nur der Grundbetrag
            self.closed, self.positions = [], {}
            self.equity_history, self.equity_long = [], []
            self.started_at = now()
            n = len(self.learned["rounds"])
        self.log("system", f"NEUSTART Runde {n + 1}: Kontostand {eq_end:,.0f} $ unter {ar.get('below_usd'):,.0f} $ - "
                           f"wieder {self.cash:,.0f} $. Gelernt: " + (", ".join(f"{so} ({src[so][1]:+.0f} $)" for so in new_block)
                           + " gesperrt" if new_block else "keine Quelle eindeutig schlecht")
                 + (f", wieder frei: {', '.join(keep)}" if keep else ""), "warn")
        self.save_state()

    def pyramid_add(self, token, pos, pyr):
        """Nachkauf: bei jedem +step_pct ueber dem ersten Kaufpreis add_pct_of_first % des ersten Einsatzes nachkaufen.
        Muss mit gehaltenem self.lock aufgerufen werden."""
        s = self.cfg["sniper"]
        first_price = pos.get("first_entry_price") or pos["entry_price"]
        first_cost = pos.get("first_cost") or pos["cost_usd"]
        adds = pos.get("adds", 0)
        if adds >= pyr.get("max_adds", 3):
            return
        gain = (pos["last_price"] / first_price - 1) * 100
        if gain < pyr.get("step_pct", 25) * (adds + 1):
            return
        size = min(first_cost * pyr.get("add_pct_of_first", 25) / 100, self.cash - 1)
        if size < s["min_position_usd"]:
            return
        fill = pos["last_price"] * (1 + self.slippage_pct(size, pos["last_liq"]) / 100)
        fee = size * s["fee_pct_per_side"] / 100 + s["network_fee_usd"]
        qty = (size - fee) / fill
        self.cash -= size
        pos["entry_price"] = (pos["qty"] * pos["entry_price"] + qty * fill) / (pos["qty"] + qty)  # Durchschnittspreis
        pos["qty"] += qty
        pos["cost_usd"] += size
        pos["adds"] = adds + 1
        pos["peak_price"] = max(pos["peak_price"], pos["last_price"])
        pos.setdefault("entry_hist", [[pos["opened_at"], first_price]]).append([now(), pos["entry_price"]])
        pos.setdefault("events", []).append([now(), f"Nachkauf {adds + 1}", fill, size, qty])
        self.log("sniper", f"NACHKAUF ${pos['symbol']} fuer ${size:,.2f} bei +{gain:.0f}% (Nachkauf {adds + 1}, MCap ${pos.get('last_mcap') or 0:,.0f})", "buy")

    def dip_add(self, token, pos, dip, m5):
        """Dip-Kauf: faellt der Kurs in einer roten Kerze (-candle_drop_pct in window_s) unter den Entry, kauft der Bot
        add_pct_of_first % des ersten Einsatzes nach und senkt so seinen Durchschnitts-Entry. Nie bei Rug-Anzeichen,
        nie kurz vor dem Stop-Loss, nur wenn noch Kaeufer da sind. Muss mit gehaltenem self.lock aufgerufen werden."""
        s = self.cfg["sniper"]
        n = pos.get("dip_adds", 0)
        if n >= dip.get("max_adds", 2) or token in self.rug_alarm:
            return
        if now() - pos.get("last_dip_at", pos["opened_at"]) < dip.get("min_gap_s", 180):
            return
        price, entry = pos["last_price"], pos["entry_price"]
        below = (1 - price / entry) * 100
        if below < dip.get("min_below_entry_pct", 8) or below > dip.get("max_below_entry_pct", 18):
            return  # zu wenig gefallen oder schon zu nah am Stop-Loss
        recent = [v for ts, v in pos.get("hist", []) if now() - ts <= dip.get("window_s", 120)]
        drop = (1 - price / max(recent)) * 100 if recent else 0
        if drop < dip.get("candle_drop_pct", 6):
            return  # keine frische rote Kerze, sondern langsames Abrutschen
        b5, s5 = fnum(m5.get("buys")), fnum(m5.get("sells"))
        if b5 < dip.get("min_buy_sell_ratio_m5", 0.8) * s5:
            return  # Verkaeufer dominieren -> eher Abverkauf als Dip
        if pos.get("entry_depth") and pos.get("last_depth", 0) < pos["entry_depth"] * (1 - dip.get("max_liq_drop_pct", 10) / 100):
            return  # Liquiditaet wird abgezogen -> Rug-Gefahr
        size = min((pos.get("first_cost") or pos["cost_usd"]) * dip.get("add_pct_of_first", 25) / 100, self.cash - 1)
        if size < s["min_position_usd"]:
            return
        fill = price * (1 + self.slippage_pct(size, pos["last_liq"]) / 100)
        fee = size * s["fee_pct_per_side"] / 100 + s["network_fee_usd"]
        qty = (size - fee) / fill
        self.cash -= size
        old = entry
        pos["entry_price"] = (pos["qty"] * entry + qty * fill) / (pos["qty"] + qty)
        pos["qty"] += qty
        pos["cost_usd"] += size
        pos["dip_adds"] = n + 1
        pos["last_dip_at"] = now()
        pos.setdefault("entry_hist", [[pos["opened_at"], pos.get("first_entry_price") or old]]).append([now(), pos["entry_price"]])
        pos.setdefault("events", []).append([now(), f"Dip {n + 1}", fill, size, qty])
        self.log("sniper", f"DIP-KAUF ${pos['symbol']} fuer ${size:,.2f} nach roter Kerze (-{drop:.0f}%), "
                           f"Entry {old:.8g} -> {pos['entry_price']:.8g}", "buy")

    def runner_dip_add(self, token, pos, run, m5):
        """Laeufer nach dem 2. Teilgewinn: bei einer roten Kerze nachkaufen und die Position vergroessern.
        Der Coin ist deutlich im Plus, der Entry steigt dadurch (gewollt). Nie bei Rug-Anzeichen, nur wenn noch Kaeufer
        da sind und die Liquiditaet nicht abgezogen wird. Muss mit gehaltenem self.lock aufgerufen werden."""
        s = self.cfg["sniper"]
        if pos.get("partial_level", 0) < run.get("after_tp_level", 2) or token in self.rug_alarm or token in self.chart_exit:
            return
        n = pos.get("runner_adds", 0)
        if n >= run.get("max_adds", 2) or now() - pos.get("last_runner_add", 0) < run.get("min_gap_s", 300):
            return
        price, entry = pos["last_price"], pos["entry_price"]
        if (price / entry - 1) * 100 < run.get("min_gain_pct", 30):
            return  # nur solange der Coin klar im Plus ist
        recent = [v for ts, v in pos.get("hist", []) if now() - ts <= run.get("window_s", 180)]
        drop = (1 - price / max(recent)) * 100 if recent else 0
        if not (run.get("min_red_pct", 8) <= drop <= run.get("max_red_pct", 20)):
            return  # keine rote Kerze - oder schon ein Absturz (dann nicht nachkaufen)
        b5, s5 = fnum(m5.get("buys")), fnum(m5.get("sells"))
        if b5 < run.get("min_buy_sell_ratio_m5", 0.8) * s5:
            return
        if pos.get("entry_depth") and pos.get("last_depth", 0) < pos["entry_depth"] * 0.9:
            return  # Liquiditaet wird abgezogen
        size = min((pos.get("first_cost") or pos["cost_usd"]) * run.get("add_pct_of_first", 25) / 100, self.cash - 1)
        if size < s["min_position_usd"]:
            return
        fill = price * (1 + self.slippage_pct(size, pos["last_liq"]) / 100)
        fee = size * s["fee_pct_per_side"] / 100 + s["network_fee_usd"]
        qty = (size - fee) / fill
        self.cash -= size
        old = entry
        pos["entry_price"] = (pos["qty"] * entry + qty * fill) / (pos["qty"] + qty)
        pos["qty"] += qty
        pos["cost_usd"] += size
        pos["runner_adds"] = n + 1
        pos["adds"] = pos.get("adds", 0) + 1
        pos["last_runner_add"] = now()
        pos.setdefault("entry_hist", [[pos["opened_at"], pos.get("first_entry_price") or old]]).append([now(), pos["entry_price"]])
        pos.setdefault("events", []).append([now(), f"Dip-Nachkauf {n + 1}", fill, size, qty])
        self.log("sniper", f"LAEUFER-NACHKAUF ${pos['symbol']} fuer ${size:,.2f} in roter Kerze (-{drop:.0f}%, Coin {(price / old - 1) * 100:+.0f}%), "
                           f"Entry {old:.8g} -> {pos['entry_price']:.8g}", "buy")

    @staticmethod
    def partial_level(ptp, n):
        """Stufe n (0, 1, 2, ...) der Teilgewinn-Leiter -> (ab +x %, y % der Position verkaufen)."""
        levels = ptp.get("levels") or [[ptp.get("at_pct", 50), ptp.get("sell_pct", 25)]]
        if n < len(levels):
            return levels[n]
        every = ptp.get("then_every_pct")
        if not every:
            return None
        return [levels[-1][0] + every * (n - len(levels) + 1), ptp.get("then_sell_pct", levels[-1][1])]

    def partial_take_profit(self, token, pos, ptp):
        """Teilgewinne stufenweise, gemessen am Durchschnittspreis (z. B. +50 %: 25 %, +100 %: 20 %, dann alle +50 %: 20 %).
        Muss mit gehaltenem self.lock aufgerufen werden."""
        s = self.cfg["sniper"]
        n = pos.get("partial_level", 1 if pos.get("partial_done") else 0)
        step = self.partial_level(ptp, n)
        gain = (pos["last_price"] / pos["entry_price"] - 1) * 100
        if not step or gain < step[0]:
            return
        pos["partial_level"] = n + 1
        pos["partial_done"] = True
        pnl = self.sell_part(token, pos, step[1] / 100, f"Teilgewinn {n + 1}: {step[1]:.0f}% verkauft bei +{gain:.0f}%", f"TP {n + 1}")
        self.log("banker", f"TEILGEWINN {n + 1} ${pos['symbol']}: {step[1]:.0f}% verkauft bei +{gain:.0f}% ({pnl:+,.2f} $), Rest laeuft weiter", "win")

    def sell_part(self, token, pos, part, reason, label):
        """Einen Teil der Position verkaufen (part = 0..1). Muss mit gehaltenem self.lock aufgerufen werden. -> Gewinn in $"""
        s = self.cfg["sniper"]
        qty = pos["qty"] * part
        gross = qty * pos["last_price"]
        proceeds = gross * (1 - self.slippage_pct(gross, pos["last_liq"]) / 100)
        proceeds = max(proceeds - proceeds * s["fee_pct_per_side"] / 100 - s["network_fee_usd"], 0)
        cost = pos["cost_usd"] * part
        self.cash += proceeds
        pos["qty"] -= qty
        pos["cost_usd"] -= cost
        pos["realized_usd"] = pos.get("realized_usd", 0) + proceeds - cost
        pos.setdefault("events", []).append([now(), label, pos["last_price"], -proceeds, qty])  # Betrag negativ = Verkauf
        pnl = proceeds - cost
        self.stash(pnl, pos, token)
        self.closed.append({
            "symbol": pos["symbol"], "token": token, "url": pos.get("url"), "partial": True, "pair": pos.get("pair"),
            "opened_at": pos["opened_at"], "closed_at": now(), "cost_usd": cost, "proceeds_usd": proceeds,
            "pnl_usd": pnl, "pnl_pct": pnl / cost * 100 if cost else 0, "reason": reason,
            "source": pos.get("source", "?"), "entry_mcap": pos.get("entry_mcap"), "exit_mcap": pos.get("last_mcap"),
            "peak_pct": (pos["peak_price"] / pos["entry_price"] - 1) * 100, "held_min": (now() - pos["opened_at"]) / 60,
            "chain": self.chain,
        })
        return pnl

    # ---------- Agent 5: Banker ----------
    def sell(self, token, reason):
        s = self.cfg["sniper"]
        with self.lock:
            pos = self.positions.pop(token, None)
            if not pos:
                return
            gross = pos["qty"] * pos["last_price"]
            slip = self.slippage_pct(gross, pos["last_liq"])
            proceeds = gross * (1 - slip / 100)
            proceeds -= proceeds * s["fee_pct_per_side"] / 100 + s["network_fee_usd"]
            proceeds = max(proceeds, 0)
            self.cash += proceeds
            pnl = proceeds - pos["cost_usd"]
            self.stash(pnl, pos, token)
            trade = {
                "symbol": pos["symbol"], "token": token, "url": pos.get("url"),
                "opened_at": pos["opened_at"], "closed_at": now(),
                "cost_usd": pos["cost_usd"], "proceeds_usd": proceeds,
                "pnl_usd": pnl, "pnl_pct": pnl / pos["cost_usd"] * 100, "reason": reason,
                "source": pos.get("source", "?"), "entry": pos.get("info", {}),
                "launchpad": pos.get("launchpad", "?"), "dex": pos.get("dex"),
                "pair": pos.get("pair"), "entry_liq": pos.get("entry_liq"), "exit_liq": pos.get("last_liq"),
                "entry_mcap": pos.get("entry_mcap"), "exit_mcap": pos.get("last_mcap"), "adds": pos.get("adds", 0),
                "peak_pct": (pos["peak_price"] / pos["entry_price"] - 1) * 100,
                "held_min": (now() - pos["opened_at"]) / 60, "exit_price": pos["last_price"], "chain": self.chain,
            }
            self.closed.append(trade)
        kind = "win" if pnl >= 0 else "loss"
        if pnl < 0:
            with self.lock:
                self.token_losses[token] = self.token_losses.get(token, 0) + 1
        self.log("banker", f"VERKAUF ${pos['symbol']} {trade['pnl_pct']:+.1f}% ({pnl:+,.2f} $) - {reason}", kind)
        rug_cfg = self.cfg.get("dev_blacklist", {})
        if "Rug-Gefahr" in reason or trade["pnl_pct"] <= -rug_cfg.get("rug_loss_pct", 40):
            dev = self.creator_of(token)
            if dev and dev_blacklist_add(self.blacklist_path, dev, {
                    "symbol": pos["symbol"], "name": pos.get("name"), "token": token, "chain": self.chain, "ts": now(),
                    "reason": reason, "pnl_pct": round(trade["pnl_pct"], 1)}):
                self.log("analyst", f"Dev-Wallet {dev[:6]}...{dev[-4:]} von ${pos['symbol']} gesperrt - kuenftig alle ihre Coins meiden", "warn")
        self.save_state()

    def record_equity(self):
        """Kontostand-Verlauf: fein (alle 10 s, letzte 2 h) und grob (alle 5 min, 60 Tage) fuer den 24h/7d/30d-Chart."""
        with self.lock:
            t, eq = now(), round(self.equity(), 2)
            if not self.equity_history or t - self.equity_history[-1][0] >= 1:  # Chart im Sekundentakt
                self.equity_history.append([t, eq])
                while self.equity_history and t - self.equity_history[0][0] > 7200:
                    self.equity_history.pop(0)
            if not self.equity_long or t - self.equity_long[-1][0] >= 300:
                self.equity_long.append([t, eq])
                while self.equity_long and t - self.equity_long[0][0] > 60 * 86400:
                    self.equity_long.pop(0)

    def equity_ranges(self, n=300):
        """Kontostand je Zeitraum (1h, 24h, 7d, 30d, All), je hoechstens n Punkte, letzter Punkt = jetzt."""
        with self.lock:
            fine, coarse = list(self.equity_history), list(self.equity_long)
            cur = [now(), round(self.equity(), 2)]
        cut = fine[0][0] if fine else cur[0]
        merged = [x for x in coarse if x[0] < cut] + fine + [cur]
        out = {}
        for key, span in (("1h", 3600), ("24h", 86400), ("7d", 7 * 86400), ("30d", 30 * 86400), ("all", None)):
            pts = merged if span is None else [x for x in merged if x[0] >= cur[0] - span]
            out[key] = downsample(pts, 1800 if key == "1h" else n)  # 1h: alle 2 s ein Punkt
        return out

    # ---------- Schleifen ----------
    def scout_loop(self):
        while not self.stop_event.is_set():
            try:
                fresh = self.scout()
                pairs = self.fetch_pairs(fresh) if fresh else {}
                if pairs and self.chain == "solana" and self.cfg.get("jupiter", {}).get("enabled", True):
                    self.fetch_organic(list(pairs))
                for token in fresh:
                    if token not in pairs:
                        self.next_check[token] = now() + 600
                for token, pair in pairs.items():
                    if self.stop_event.is_set():
                        break
                    ok, reason, info = self.analyze(pair)
                    sym = pair["baseToken"].get("symbol", "?")
                    self.symbols[token] = sym
                    fb = self.fomo_counts().get(token)
                    if fb:
                        info["fomo_buyers"], info["fomo_sellers"] = fb
                    self.next_check[token] = now() + info.get("recheck_min", 5) * 60
                    if info.get("young"):
                        self.watch[token] = now() + 3600  # bis zu 1 h beobachten, bis er alt genug ist
                    elif ok or info.get("recheck_min", 0) >= 60:
                        self.watch.pop(token, None)
                    with self.lock:
                        self.stats["analyzed"] += 1
                        self.analyst_view = {"symbol": sym, "ok": ok, "reason": reason, "ts": now()}
                        if ok:
                            self.stats["passed"] += 1
                        else:
                            self.stats["rejected"] += 1
                            key = kill_label(reason)
                            self.stats["kills"][key] = self.stats["kills"].get(key, 0) + 1
                    if ok:
                        self.log("analyst", f"${sym} freigegeben - Liq ${info['liq']:,.0f}, {info['ch_h1']:+.0f}% 1h", "pass")
                        self.buy(pair, info)
                    else:
                        self.log("analyst", f"${sym} abgelehnt: {reason}", "reject")
            except Exception as e:
                self.errors += 1
                self.log("system", f"Scout-Schleife: {e}", "error")
            self.stop_event.wait(self.cfg["scout_interval_s"])

    # ---------- Live-Stream: jede neue Pump.fun/LetsBonk-Coin + Abschluesse (PumpPortal) ----------
    def stream_loop(self):
        c = self.cfg.get("pumpportal", {})
        if self.chain != "solana" or not c.get("enabled"):
            return
        backoff = 5
        while not self.stop_event.is_set():
            ws = None
            try:
                ws = MiniWebSocket("pumpportal.fun", "/api/data")
                ws.send_json({"method": "subscribeNewToken"})
                ws.send_json({"method": "subscribeMigration"})
                self.log("scout", "Live-Stream verbunden: alle neuen Pump.fun-Coins + Abschluesse")
                backoff = 5
                while not self.stop_event.is_set():
                    m = ws.recv_json()
                    mint = m.get("mint")
                    if not mint:
                        continue
                    t = now()
                    with self.lock:
                        if m.get("txType") == "migrate":
                            # Abschluss: Coin wechselt von der Bonding-Kurve an eine echte Boerse -> sofort pruefen
                            self.stats["stream_grad"] += 1
                            self.source[mint] = "PP-Abschluss"
                            self.watch[mint] = t + 7200
                            self.next_check[mint] = 0
                        else:
                            self.stats["stream_new"] += 1
                            if m.get("signature"):
                                self.create_sig[mint] = [m["signature"], t, m.get("bondingCurveKey")]  # fuer den Sniper/Bundler-Check
                            if m.get("traderPublicKey"):
                                self.creators[mint] = m["traderPublicKey"]
                            self.source.setdefault(mint, "PP-Neu")
                            self.watch.setdefault(mint, t + c.get("watch_minutes", 60) * 60)
                            self.next_check.setdefault(mint, t + c.get("first_check_minutes", 5) * 60)
                        if mint not in self.first_seen:
                            self.first_seen[mint] = t
                            self.run_seen += 1
                            self.stats["unique"] = len(self.first_seen)
            except Exception as e:
                if not self.stop_event.is_set():
                    self.log("scout", f"Live-Stream getrennt ({e}) - neuer Versuch in {backoff}s", "warn")
            finally:
                if ws:
                    ws.close()
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, 120)

    def early_rpc(self, mint):
        """Erste Kaeufer eines Coins ueber die Solana-RPC: Kaeufe im Start-Block = Bundler, in den naechsten Bloecken = Sniper.
        Dazu ihr AKTUELLER Bestand. -> {"bund": %, "snip": %, "dev": %} oder None (unbekannt). 5 min zwischengespeichert."""
        hr = self.cfg.get("holder_rules", {})
        hit = self.early.get(mint)
        if hit and now() - hit[0] < 300:
            return hit[1]
        url = hr.get("rpc_url") or self.cfg.get("fomo", {}).get("rpc_url", "https://api.mainnet-beta.solana.com")

        def call(method, params):
            for attempt in range(3):
                try:
                    d = rpc_call(url, method, params, timeout=20)
                except Exception:
                    d = {}
                if "result" in d:
                    time.sleep(hr.get("rpc_delay_s", 0.15))
                    return d["result"]
                if (d.get("error") or {}).get("code") in (-32007, -32009, -32004):
                    raise RuntimeError("Block uebersprungen")  # kein Fehler: in diesem Slot gab es keinen Block
                time.sleep(1.5 * (attempt + 1))  # Rate-Limit der oeffentlichen RPC
            raise RuntimeError(f"RPC {method} fehlgeschlagen")

        res = None
        try:
            tx_opt = {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
            dev, s0 = None, None
            cs = self.create_sig.get(mint)
            if cs:  # Erstellung live gesehen: Start-Block direkt aus der Signatur
                tx = call("getTransaction", [cs[0], tx_opt])
                if tx:
                    s0 = tx.get("slot")
                    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
                    dev = keys[0].get("pubkey") if keys and isinstance(keys[0], dict) else None
            if s0 is None:  # sonst bis zur aeltesten Transaktion zurueckblaettern; bei viel Handel ueber mehrere Checks hinweg
                cur = self.sig_cursor.get(mint)  # wo der letzte Check aufgehoert hat (aeltere Signaturen kommen nicht dazu)
                before, last = (cur["signature"], cur) if cur else (None, None)
                for _ in range(hr.get("max_pages", 10)):
                    opt = {"limit": 1000}
                    if before:
                        opt["before"] = before
                    page = call("getSignaturesForAddress", [mint, opt]) or []
                    if page:
                        last = page[-1]
                    if len(page) < 1000:
                        self.sig_cursor.pop(mint, None)
                        break
                    before = page[-1]["signature"]
                else:
                    self.sig_cursor[mint] = {"signature": last["signature"], "slot": last["slot"], "ts": now()}
                    raise RuntimeError("Start noch nicht gefunden (viel Handel) - suche beim naechsten Check weiter")
                if not last:
                    raise RuntimeError("keine Transaktionen")
                first = last
                s0 = first["slot"]
                tx = call("getTransaction", [first["signature"], tx_opt]) or {}
                keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
                dev = keys[0].get("pubkey") if keys and isinstance(keys[0], dict) else None
            # Bonding-Kurve/Pool bekommt beim Start fast alle Tokens: das sind keine Kaeufer
            skip = {cs[2]} if cs and len(cs) > 2 and cs[2] else set()
            kind = {}
            for slot in range(s0, s0 + hr.get("sniper_slots", 10) + 1):  # Start-Block + die naechsten ~4 Sekunden
                try:
                    blk = call("getBlock", [slot, {"encoding": "jsonParsed", "transactionDetails": "accounts", "rewards": False,
                                                   "maxSupportedTransactionVersion": 1}])
                except RuntimeError:
                    continue  # uebersprungener Block
                for txb in (blk or {}).get("transactions") or []:
                    meta = txb.get("meta") or {}
                    if meta.get("err"):
                        continue
                    bal = {}
                    for side, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
                        for b in meta.get(side) or []:
                            if b.get("mint") == mint and b.get("owner"):
                                bal[b["owner"]] = bal.get(b["owner"], 0) + sign * fnum((b.get("uiTokenAmount") or {}).get("uiAmount"))
                    for owner, delta in bal.items():
                        if delta >= 5e8:  # >= halbe Menge auf einmal = Bonding-Kurve/Pool, kein Kaeufer
                            skip.add(owner)
                        elif delta > 0 and owner != dev and owner not in kind and owner not in skip:
                            kind[owner] = "b" if slot == s0 else "s"
            supply = fnum((call("getTokenSupply", [mint]) or {}).get("value", {}).get("uiAmount"))
            if supply <= 0:
                raise RuntimeError("Menge unbekannt")
            hold = {}
            kind = {w: k for w, k in kind.items() if w not in skip}
            for w in [w for w in kind][:hr.get("max_wallets", 40)] + ([dev] if dev else []):
                accs = (call("getTokenAccountsByOwner", [w, {"mint": mint}, {"encoding": "jsonParsed"}]) or {}).get("value") or []
                hold[w] = sum(fnum(((((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {})
                                   .get("tokenAmount", {}).get("uiAmount")) for a in accs)
            pct = lambda k: sum(v for w, v in hold.items() if kind.get(w) == k) / supply * 100
            res = {"bund": pct("b"), "snip": pct("s"), "dev": hold.get(dev, 0) / supply * 100 if dev else None,
                   "n_bund": sum(1 for k in kind.values() if k == "b"), "n_snip": sum(1 for k in kind.values() if k == "s")}
        except Exception as e:
            self.log("analyst", f"Sniper/Bundler-Check {mint[:6]}...: {e}", "warn")
        if res is not None or mint not in self.sig_cursor:  # Suche noch im Gange -> nicht merken, beim naechsten Check weiter
            self.early[mint] = (now(), res)
        return res

    def holder_risk(self, token, info=None):
        """Regel (16.12.): nicht kaufen, wenn Sniper/Bundler/Dev zu viel halten. -> Grund oder None
        Ausnahmen (17.12.): etablierte Coins (Marktwert/Liquiditaet/Alter hoch) -> Sniper/Bundler egal, nur Dev zaehlt."""
        hr = self.cfg.get("holder_rules", {})
        if not hr.get("enabled", True) or self.chain != "solana":
            return None
        ex, info = hr.get("exceptions", {}), info or {}
        if ex and (fnum(info.get("mcap")) >= ex.get("min_mcap_usd", 1e18) or fnum(info.get("liq")) >= ex.get("min_liq_usd", 1e18)
                   or fnum(info.get("age_min")) / 60 >= ex.get("min_age_h", 1e18)) and fnum(info.get("age_min")) < 1e8:
            return self.dev_risk(token, hr)
        dev, e = None, self.early_rpc(token)
        if e:
            if e["bund"] > hr.get("max_bundler_pct", 1):
                return f"Bundler halten {e['bund']:.1f}% (max {hr.get('max_bundler_pct', 1)}%)"
            if e["snip"] > hr.get("max_sniper_pct", 1):
                return f"Sniper halten {e['snip']:.1f}% (max {hr.get('max_sniper_pct', 1)}%)"
            dev = e.get("dev")
        rc = self.rugcheck(token) or {}
        sup, cb = fnum((rc.get("token") or {}).get("supply")), rc.get("creatorBalance")
        if sup > 0 and cb is not None:
            dev = max(dev or 0, fnum(cb) / sup * 100)
        if dev is not None and dev > hr.get("max_dev_pct", 3):
            return f"Dev haelt {dev:.1f}% (max {hr.get('max_dev_pct', 3)}%)"
        if not e and hr.get("rugcheck_fallback", True) and sup > 0 and "insiderNetworks" in rc:
            # Start nicht findbar (alter Coin, sehr viel Handel): RugCheck-Insider-Netzwerke (gebuendelte Wallets) als Ersatz
            ins = sum(fnum(n.get("currentHolding")) for n in rc.get("insiderNetworks") or []) / sup * 100
            lim = min(hr.get("max_bundler_pct", 1), hr.get("max_sniper_pct", 1))
            if ins > lim:
                return f"Bundler/Insider halten {ins:.1f}% laut RugCheck (max {lim}%)"
            return None
        if not e and hr.get("require_known"):
            return "Sniper/Bundler-Check nicht moeglich"
        return None

    def dev_risk(self, token, hr):
        """Nur Dev-Anteil pruefen (RugCheck creatorBalance) - fuer etablierte Coins."""
        rc = self.rugcheck(token) or {}
        sup, cb = fnum((rc.get("token") or {}).get("supply")), rc.get("creatorBalance")
        if sup > 0 and cb is not None and fnum(cb) / sup * 100 > hr.get("max_dev_pct", 3):
            return f"Dev haelt {fnum(cb) / sup * 100:.1f}% (max {hr.get('max_dev_pct', 3)}%)"
        return None

    def wallet_watch_loop(self):
        """Wallets bestimmter Trader beobachten (z. B. Numerooo0 laut Kolscan) bis zu einem Enddatum.
        Jeder Kauf/Verkauf wird mitgeschrieben; gekaufte Coins prueft der Analyst sofort (gekauft wird nur, wenn alle
        Regeln passen)."""
        c = self.cfg.get("watch_wallets", {})
        if self.chain != "solana" or not c.get("enabled") or not c.get("wallets"):
            return
        url = c.get("rpc_url", self.cfg.get("fomo", {}).get("rpc_url", "https://api.mainnet-beta.solana.com"))
        try:
            until = datetime.fromisoformat(c.get("until", "2100-01-01T00:00:00Z").replace("Z", "+00:00")).timestamp()
        except ValueError:
            until = now() + 86400
        self.log("scout", f"beobachte {len(c['wallets'])} Trader-Wallets bis {time.strftime('%d.%m. %H:%M', time.localtime(until))}: "
                          + ", ".join(c["wallets"]))
        while not self.stop_event.is_set() and now() < until:
            for who, wallet in c["wallets"].items():
                if self.stop_event.is_set():
                    break
                try:
                    opts = {"limit": 20}
                    last = self.ww_last_sig.get(wallet)
                    if last:
                        opts["until"] = last
                    sigs = rpc_call(url, "getSignaturesForAddress", [wallet, opts]).get("result") or []
                    if not sigs:
                        continue
                    self.ww_last_sig[wallet] = sigs[0]["signature"]
                    if not last:
                        sigs = sigs[:5]  # beim Start nur die letzten Trades zeigen, nicht die ganze Historie
                    for sg in reversed([x for x in sigs if not x.get("err")]):
                        tx = (rpc_call(url, "getTransaction", [sg["signature"], {"encoding": "jsonParsed",
                              "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}]) or {}).get("result")
                        if tx:
                            self.wallet_trade(who, wallet, tx, fresh=bool(last))
                        time.sleep(0.4)
                except urllib.error.HTTPError as e:
                    time.sleep(10 if e.code == 429 else 2)
                except Exception as e:
                    self.log("scout", f"Wallet {who}: {e}", "warn")
            self.stop_event.wait(c.get("poll_s", 20))

    def wallet_trade(self, who, wallet, tx, fresh=True):
        meta = tx.get("meta") or {}
        if meta.get("err"):
            return
        amt = lambda b: fnum((b.get("uiTokenAmount") or {}).get("uiAmount"))
        pre = {b["mint"]: amt(b) for b in meta.get("preTokenBalances") or [] if b.get("owner") == wallet}
        post = {b["mint"]: amt(b) for b in meta.get("postTokenBalances") or [] if b.get("owner") == wallet}
        acc = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys", [])
        keys = [k.get("pubkey") if isinstance(k, dict) else k for k in acc]
        if wallet not in {k.get("pubkey") for k in acc if isinstance(k, dict) and k.get("signer")}:
            return  # nicht selbst gehandelt (z. B. jemand schickt ihm Coins)
        sol = 0.0
        if wallet in keys:
            i = keys.index(wallet)
            sol = (fnum((meta.get("postBalances") or [0] * (i + 1))[i]) - fnum((meta.get("preBalances") or [0] * (i + 1))[i])) / 1e9
        ts = tx.get("blockTime") or now()
        # bezahlt/erhalten in SOL, WSOL oder USDC (sonst nur Transfer/Airdrop, z. B. Spam-Coins -> ignorieren)
        quote = sol + sum((post.get(m, 0) - pre.get(m, 0)) * (1 if m == WSOL else 1 / 150) for m in (WSOL, USDC_MINT))
        for mint in set(pre) | set(post):
            if mint in IGNORE_TOKENS:
                continue
            d = post.get(mint, 0) - pre.get(mint, 0)
            if not d:
                continue
            if d > 0 and quote < -0.001:
                side = "Kauf"
            elif d < 0 and quote > 0.001:
                side = "Verkauf"
            else:
                continue
            sol = quote
            rec = {"ts": ts, "who": who, "wallet": wallet, "mint": mint, "side": side, "sol": round(abs(sol), 3),
                   "symbol": self.symbols.get(mint)}
            with self.lock:
                self.ww_trades.append(rec)
                del self.ww_trades[:-200]
                if side == "Kauf" and fresh and mint not in self.positions:
                    self.source[mint] = f"Wallet {who}"
                    self.next_check[mint] = 0
                    self.watch[mint] = max(self.watch.get(mint, 0), now() + 7200)
            if fresh:
                self.log("scout", f"WALLET {who}: {side} ${rec['symbol'] or mint[:6] + '…'} ({abs(sol):.2f} SOL)", "buy" if side == "Kauf" else "info")
            c = self.cfg.get("watch_wallets", {})
            if fresh and side == "Kauf" and c.get("copy_buy"):
                self.copy_buy(mint, who)
            elif fresh and side == "Verkauf" and c.get("copy_sell"):
                with self.lock:
                    pos = self.positions.get(mint)
                    mine = pos and str(pos.get("source", "")).startswith("Wallet ")
                if mine:
                    self.sell(mint, f"Copy-Verkauf: {who} hat verkauft")

    def copy_buy(self, mint, who):
        """Copy-Trading: Kauf einer beobachteten Wallet sofort nachmachen (auch Coins auf der Bonding-Kurve).
        Schutz: Dev-Sperrliste, Coin muss einen Preis haben; danach gelten Stop-Loss und die anderen Ausstiegsregeln."""
        with self.lock:
            if mint in self.positions:
                return
        p = self.fetch_pairs([mint]).get(mint)
        if not p or fnum(p.get("priceUsd")) <= 0:
            self.log("sniper", f"Copy-Kauf {who}: {mint[:6]}… noch ohne Kurs bei DexScreener - uebersprungen", "warn")
            return
        dev = self.creators.get(mint)
        if dev and dev in self.blacklist:
            self.log("sniper", f"Copy-Kauf {who}: ${p['baseToken'].get('symbol', '?')} - Dev auf Sperrliste, kein Kauf", "warn")
            return
        mcap = fnum(p.get("marketCap") or p.get("fdv"))
        created = fnum(p.get("pairCreatedAt")) / 1000
        info = {"liq": max(fnum((p.get("liquidity") or {}).get("usd")), mcap * 0.8), "mcap": mcap,
                "age_min": (now() - created) / 60 if created else 0,
                "ch_h1": fnum((p.get("priceChange") or {}).get("h1")), "copy_of": who}
        with self.lock:
            self.source[mint] = f"Wallet {who}"
            self.symbols[mint] = p["baseToken"].get("symbol", "?")
        self.log("analyst", f"Copy-Kauf: {who} hat ${self.symbols[mint]} gekauft - kaufe mit", "pass")
        self.buy(p, info)

    def after_exit_loop(self):
        """Lern-Log: verkaufte Coins noch 6 h weiter verfolgen (alle 5 min). So sieht man, ob ein Verkauf zu frueh war
        (Coin ist danach weit gestiegen) oder richtig (Coin ist danach weiter gefallen)."""
        while not self.stop_event.wait(300):
            try:
                with self.lock:
                    todo = [t for t in self.closed[-200:] if not t.get("partial") and t.get("pair") and t.get("exit_price")
                            and now() - t["closed_at"] <= 6 * 3600]
                if not todo:
                    continue
                pairs = self.fetch_by_pair({t["pair"] for t in todo})
                with self.lock:
                    for t in todo:
                        p = pairs.get(t["pair"])
                        price = fnum((p or {}).get("priceUsd"))
                        if price <= 0:
                            continue
                        ch = (price / t["exit_price"] - 1) * 100
                        a = t.setdefault("after", {"max_pct": ch, "min_pct": ch})
                        a["max_pct"], a["min_pct"], a["now_pct"] = max(a["max_pct"], ch), min(a["min_pct"], ch), ch
                        a["hours"] = round((now() - t["closed_at"]) / 3600, 1)
            except Exception as e:
                self.log("system", f"Lern-Log: {e}", "warn")

    def hot_loop(self):
        """Pump.fun "Heiss"/Top-Performer ohne API-Schluessel: alle neuen Pump.fun-Coins der letzten Stunden (Live-Stream)
        jede Minute bei DexScreener abfragen und nach Volumen/Kaeufen der letzten 5 min sortieren. Die heissesten Coins
        mit echter Liquiditaet prueft der Analyst sofort; Coins noch auf der Bonding-Kurve bleiben auf der Beobachtungsliste,
        bis sie an die Boerse wechseln."""
        c = self.cfg.get("pumpfun_hot", {})
        if self.chain != "solana" or not c.get("enabled"):
            return
        last_log = 0
        while not self.stop_event.wait(c.get("interval_s", 60)):
            try:
                t = now()
                with self.lock:
                    mints = [m for m, ts in self.first_seen.items()
                             if t - ts <= c.get("track_hours", 6) * 3600 and m not in self.pf_dead
                             and str(self.source.get(m, "")).startswith(("PP", "PF"))]
                mints = mints[-c.get("max_tokens", 1200):]
                with self.lock:
                    mints += [m for m in list(getattr(self, "lab_pending", {})) + list(getattr(self, "late_pending", {})) if m not in set(mints)]
                pairs = self.fetch_pairs(mints) if mints else {}
                try:
                    self.lab_observe(pairs, t)
                except Exception as e:
                    self.log("scout", f"Frisch-Labor: {e}", "warn")
                rows = []
                for m, p in pairs.items():
                    h1 = (p.get("txns") or {}).get("h1") or {}
                    if fnum(h1.get("buys")) + fnum(h1.get("sells")) < 5 and t - self.first_seen.get(m, t) > 1800:
                        self.pf_dead.add(m)  # seit einer Stunde kaum Handel -> nicht weiter verfolgen
                        continue
                    tx = (p.get("txns") or {}).get("m5") or {}
                    buys, vol5 = fnum(tx.get("buys")), fnum((p.get("volume") or {}).get("m5"))
                    if buys >= c.get("min_buys_m5", 15) and vol5 >= c.get("min_volume_m5_usd", 3000):
                        liq = fnum((p.get("liquidity") or {}).get("usd"))
                        rows.append((vol5, m, p["baseToken"].get("symbol", "?"), buys, fnum(p.get("marketCap") or p.get("fdv")), liq))
                for m in mints:
                    if m not in pairs and t - self.first_seen.get(m, t) > 1800:
                        self.pf_dead.add(m)  # DexScreener kennt ihn nach 30 min noch nicht -> tot
                rows.sort(reverse=True)
                top = rows[:c.get("top_n", 15)]
                min_liq = self.cfg["analyst"]["min_liquidity_usd"]
                with self.lock:
                    self.pf_hot = [m for v, m, sym, b, mc, liq in top if liq >= min_liq and m not in self.positions]
                    self.pf_hot_view = [[sym, m, round(v), int(b), round(mc), liq >= min_liq] for v, m, sym, b, mc, liq in top[:10]]
                    for v, m, *_ in top:  # heisse Coins laenger beobachten (auch wenn sie noch auf der Bonding-Kurve sind)
                        self.watch[m] = max(self.watch.get(m, 0), t + c.get("track_hours", 6) * 3600)
                    self.stats["pf_hot"] = len(top)
                if top and t - last_log >= 300:
                    last_log = t
                    self.log("scout", "Pump.fun heiss: " + ", ".join(f"${sym} ${v / 1e3:.0f}k/5min" for v, m, sym, *_ in top[:6])
                             + f" ({len(mints)} Coins verfolgt)")
            except Exception as e:
                self.log("scout", f"Pump.fun-Heiss-Liste: {e}", "warn")

    # ---------- Frisch-Labor: frische Pump.fun-Coins beobachten und daraus lernen ----------
    # Stufe 1: mit 5 min erfassen, 30 min beobachten -> hoch / seitwaerts / tot.
    # Stufe 2: "seitwaerts"-Coins bis zu 6 h weiter beobachten -> spaet hoch (+50 % vor -15 %) oder nicht.
    LAB_FEATURES = [  # (Name fuers Dashboard, Einheit)
        ("Marktwert", "$"), ("Volumen 5 min", "$"), ("Kaeufe 5 min", ""), ("Verkaeufe 5 min", ""),
        ("Kaeufer pro Verkaeufer 5 min", "x"), ("Kurs 5 min", "%"), ("Volumen 1 h", "$"), ("Trades 1 h", ""),
        ("Kaeufer pro Verkaeufer 1 h", "x"), ("Ø Trade 1 h", "$"), ("noch auf der Bonding-Kurve", ""),
    ]

    @staticmethod
    def lab_features(p):
        tx = p.get("txns") or {}
        m5, h1 = tx.get("m5") or {}, tx.get("h1") or {}
        b5, s5, bh, sh = fnum(m5.get("buys")), fnum(m5.get("sells")), fnum(h1.get("buys")), fnum(h1.get("sells"))
        vol = p.get("volume") or {}
        v5, vh = fnum(vol.get("m5")), fnum(vol.get("h1"))
        return [round(fnum(p.get("marketCap") or p.get("fdv"))), round(v5), b5, s5, round(b5 / (s5 + 1), 2),
                round(fnum((p.get("priceChange") or {}).get("m5")), 1), round(vh), bh + sh, round(bh / (sh + 1), 2),
                round(vh / max(bh + sh, 1), 1), 1 if p.get("dexId") == "pumpfun" else 0]

    def lab_load(self):
        self.lab_samples, self.lab_pending, self.lab_seen, self.lab_model = [], {}, set(), None
        self.late_samples, self.late_pending, self.late_model = [], {}, None
        self.lab_last_save = self.lab_last_train = 0
        if not os.path.exists(LAB_PATH):
            return
        try:
            with open(LAB_PATH, encoding="utf-8") as f:
                d = json.load(f)
            self.lab_samples = d.get("samples", [])
            for smp in self.lab_samples:  # alte Etiketten: Kurs nie bewegt = kein Handel mehr = tot
                if smp.get("label") == "seitwaerts" and not smp.get("hi") and not smp.get("lo"):
                    smp["label"], smp["no_trades"] = "tot", True
            late_h = self.cfg.get("fresh_lab", {}).get("late_horizon_h", 6)
            self.lab_pending = {smp["m"]: smp for smp in d.get("pending", []) if now() - smp["ts"] < 3 * 3600}
            self.late_samples = d.get("late_samples", [])
            self.late_pending = {smp["m"]: smp for smp in d.get("late_pending", []) if now() - smp["ts"] < (late_h + 1) * 3600}
            self.lab_seen = {smp["m"] for smp in self.lab_samples} | set(self.lab_pending)
            self.lab_train()
            self.log("scout", f"Frisch-Labor geladen: {len(self.lab_samples)} frische Coins, {len(self.late_samples)} Seitwaerts-Coins ausgewertet")
        except Exception as e:
            self.log("system", f"lab.json unlesbar ({e}) - Labor startet leer", "warn")

    def lab_save(self):
        keep = self.cfg.get("fresh_lab", {}).get("keep_samples", 4000)
        tmp = LAB_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"samples": self.lab_samples[-keep:], "pending": list(self.lab_pending.values()),
                       "late_samples": self.late_samples[-keep:], "late_pending": list(self.late_pending.values())},
                      f, separators=(",", ":"))
        os.replace(tmp, LAB_PATH)
        self.lab_last_save = now()

    def lab_fit(self, samples, pos_label, min_samples, min_ups, key="f"):
        """Einfaches Bayes-Modell: jedes Merkmal in 5 Stufen (Quantile), pro Stufe wie oft das Ziel eintrat."""
        c = self.cfg.get("fresh_lab", {})
        data = [s for s in samples[-c.get("train_window", 3000):] if s.get("label") and s.get(key)]
        ups = sum(1 for s in data if s["label"] == pos_label)
        if len(data) < min_samples or ups < min_ups:
            return None
        model = {"n": len(data), "ups": ups, "base": ups / len(data), "edges": [], "up": [], "no": [], "key": key}
        for i in range(len(self.LAB_FEATURES)):
            vals = sorted(s[key][i] for s in data)
            edges = sorted({vals[int(len(vals) * q)] for q in (0.2, 0.4, 0.6, 0.8)})
            cu, cn = [0] * (len(edges) + 1), [0] * (len(edges) + 1)
            for s in data:
                b = sum(1 for e in edges if s[key][i] >= e)
                (cu if s["label"] == pos_label else cn)[b] += 1
            model["edges"].append(edges)
            model["up"].append(cu)
            model["no"].append(cn)
        return model

    def lab_train(self):
        c = self.cfg.get("fresh_lab", {})
        self.lab_last_train = now()
        self.lab_model = self.lab_fit(self.lab_samples, "hoch", c.get("min_samples", 150), c.get("min_ups", 15))
        self.late_model = self.lab_fit(self.late_samples, "spaet hoch", c.get("late_min_samples", 100),
                                       c.get("late_min_ups", 10), key="f30")

    @staticmethod
    def lab_prob(m, f):
        if not m or not f:
            return None
        import math
        nu, nn = m["ups"], m["n"] - m["ups"]
        lo = math.log(nu / max(nn, 1))
        for i, edges in enumerate(m["edges"]):
            b = sum(1 for e in edges if f[i] >= e)
            nb = len(edges) + 1
            lo += 0.5 * math.log(((m["up"][i][b] + 1) / (nu + nb)) / ((m["no"][i][b] + 1) / (nn + nb)))  # 0.5: Merkmale haengen zusammen
        return 1 / (1 + math.exp(-lo))

    def lab_predict(self, f):
        return self.lab_prob(self.lab_model, f)

    def lab_pick_stats(self, samples=None):
        c = self.cfg.get("fresh_lab", {})
        samples = self.lab_samples if samples is None else samples
        picks = [s for s in samples if s.get("pick") and s.get("label")][-c.get("pick_window", 30):]
        if not picks:
            return {"n": 0, "hit": 0, "avg_ret": 0}
        good = ("hoch", "spaet hoch")
        return {"n": len(picks), "hit": sum(1 for s in picks if s["label"] in good) / len(picks),
                "avg_ret": sum(s["ret"] for s in picks) / len(picks)}

    def lab_proven(self, samples):
        c = self.cfg.get("fresh_lab", {})
        ps = self.lab_pick_stats(samples)
        return ps["n"] >= c.get("min_picks", 10) and ps["avg_ret"] >= c.get("min_pick_avg_ret", 5)

    @staticmethod
    def lab_track(s, price, t, stop=None, tp=None):
        ch = (price / s["price"] - 1) * 100
        s["hi"], s["lo"], s["last"], s["seen"] = max(s["hi"], ch), min(s["lo"], ch), ch, t
        if stop is not None and not s.get("tp_hit") and s["lo"] <= -stop:
            s["stop_hit"] = True
        if tp is not None and not s.get("stop_hit") and s["hi"] >= tp:
            s["tp_hit"] = True

    def lab_observe(self, pairs, t):
        """Wird jede Minute aus hot_loop mit den DexScreener-Daten aller frischen Pump.fun-Coins aufgerufen."""
        c = self.cfg.get("fresh_lab", {})
        if not c.get("enabled"):
            return
        horizon, stop = c.get("horizon_min", 30) * 60, self.cfg["risk"]["stop_loss_pct"]
        late_h, late_tp = c.get("late_horizon_h", 6) * 3600, c.get("late_up_pct", 50)
        cost = 2 * (self.cfg["sniper"]["base_slippage_pct"] + self.cfg["sniper"]["fee_pct_per_side"])
        to_buy = []  # (Mint, Pair, Merkmale, Chance, Art)
        with self.lock:
            for m, p in pairs.items():
                price = fnum(p.get("priceUsd"))
                if price <= 0:
                    continue
                if m in self.late_pending:
                    self.lab_track(self.late_pending[m], price, t, stop, late_tp)
                s = self.lab_pending.get(m)
                if s:
                    self.lab_track(s, price, t)
                    continue
                if m in self.lab_seen or m not in self.first_seen:
                    continue
                age = (t - self.first_seen[m]) / 60
                if not (c.get("snapshot_min", 5) <= age < c.get("snapshot_min", 5) + c.get("snapshot_window_min", 3)):
                    continue
                self.lab_seen.add(m)
                f = self.lab_features(p)
                prob = self.lab_predict(f)
                s = {"m": m, "sym": p["baseToken"].get("symbol", "?"), "ts": t, "price": price, "f": f,
                     "hi": 0.0, "lo": 0.0, "last": 0.0, "seen": t}
                # Labor-Regel (gelernt aus 4.000 frischen Coins, 15.12.): Volumen in den ersten 5 min, mehr Kaeufer als
                # Verkaeufer und kein Absturz -> im Schnitt +56 % je Trade (75 % verlieren, wenige laufen 3-15x)
                rl = c.get("rule") or {}
                if rl.get("enabled") and f[1] >= rl.get("min_vol5", 500) and f[8] >= rl.get("min_buyers_per_seller", 1.5) \
                        and f[5] >= rl.get("min_ch5", -25) and rl.get("min_mcap", 0) <= f[0] <= rl.get("max_mcap", 1e12):
                    s["rule"] = True
                    to_buy.append((m, p, f, prob or 0, "regel"))
                if prob is not None:
                    s["p"] = round(prob, 3)
                    if prob >= c.get("min_prob", 0.3) and prob >= self.lab_model["base"] * c.get("min_lift", 2):
                        s["pick"] = True
                        # gelernt (13.-15.12.): Coins unter 5k $ Marktwert verlieren auch mit Modell, ueber 50k bringt es nichts
                        if c.get("buy_min_mcap", 0) <= f[0] <= c.get("buy_max_mcap", 1e12) and not s.get("rule"):
                            to_buy.append((m, p, f, prob, "frisch"))
                self.lab_pending[m] = s
            # Stufe 1 abschliessen (nach 30 min)
            for m, s in list(self.lab_pending.items()):
                if t - s["ts"] < horizon:
                    continue
                del self.lab_pending[m]
                gone = t - s["seen"] > 600  # 10 min keine Daten mehr -> tot
                no_trades = not s["hi"] and not s["lo"]  # Kurs hat sich nie bewegt -> niemand handelt mehr -> tot
                final = min(s["last"], -90) if gone else s["last"]
                # simulierter Trade mit den Bot-Regeln: Stop-Loss, sonst Verkauf nach 30 min
                ret = (-stop - 3 if s["lo"] <= -stop else final) - cost
                label = "hoch" if ret >= c.get("up_pct", 20) else "tot" if final <= c.get("dead_pct", -50) or no_trades else "seitwaerts"
                s.update(final=round(final, 1), hi=round(s["hi"], 1), lo=round(s["lo"], 1), ret=round(ret, 1), label=label)
                if no_trades:
                    s["no_trades"] = True
                for k in ("last", "seen"):
                    s.pop(k, None)
                self.lab_samples.append(s)
                # Stufe 2: Seitwaerts-Coins bis zu 6 h weiter beobachten (ab dem Kurs nach 30 min)
                p = pairs.get(m)
                if label == "seitwaerts" and c.get("late_enabled", True) and p and fnum(p.get("priceUsd")) > 0:
                    f30 = self.lab_features(p)
                    ls = {"m": m, "sym": s["sym"], "ts": t, "price": fnum(p.get("priceUsd")), "f": s["f"], "f30": f30,
                          "hi": 0.0, "lo": 0.0, "last": 0.0, "seen": t}
                    lp = self.lab_prob(self.late_model, f30)
                    if lp is not None:
                        ls["p"] = round(lp, 3)
                        if lp >= c.get("late_min_prob", 0.3) and lp >= self.late_model["base"] * c.get("min_lift", 2):
                            ls["pick"] = True
                            if c.get("late_buy", True):  # gelernt: spaete Picks brachten im Schnitt -3 %
                                to_buy.append((m, p, f30, lp, "spaet"))
                    self.late_pending[m] = ls
            # Stufe 2 abschliessen (nach 6 h oder sobald +50 % / Stop erreicht ist)
            for m, s in list(self.late_pending.items()):
                gone = t - s["seen"] > 1800
                if not (s.get("tp_hit") or s.get("stop_hit") or gone or t - s["ts"] >= late_h):
                    continue
                del self.late_pending[m]
                if s.get("tp_hit"):
                    ret, label = late_tp - cost, "spaet hoch"
                elif s.get("stop_hit") or gone:
                    ret, label = -stop - 3 - cost, "nicht"
                else:
                    ret, label = s["last"] - cost, "nicht"
                s.update(hi=round(s["hi"], 1), lo=round(s["lo"], 1), ret=round(ret, 1), label=label,
                         hours=round((t - s["ts"]) / 3600, 1))
                for k in ("last", "seen", "tp_hit", "stop_hit"):
                    s.pop(k, None)
                self.late_samples.append(s)
            keep = c.get("keep_samples", 4000)
            del self.lab_samples[:-keep]
            del self.late_samples[:-keep]
            if t - self.lab_last_train >= 600:
                self.lab_train()
            if t - self.lab_last_save >= 120:
                self.lab_save()
            proven = {"frisch": self.lab_proven(self.lab_samples), "spaet": self.lab_proven(self.late_samples)}
            lab_open = sum(1 for pos in self.positions.values() if pos.get("source") in ("Frisch-Labor", "Spaet-Labor", "Labor-Regel"))
        for m, p, f, prob, kind in to_buy:
            sym = p["baseToken"].get("symbol", "?")
            what = {"frisch": "frisch", "regel": "Labor-Regel"}.get(kind, "seitwaerts, spaeter hoch")
            if not (c.get("buy") and (kind == "regel" or proven[kind])):
                self.log("analyst", f"Labor-Probe-Pick ${sym} ({what}, {prob:.0%} Chance) - noch kein Kauf, Modell muss sich erst beweisen")
                continue
            if lab_open >= c.get("max_open", 3) or m in self.positions:
                continue
            dev = self.creators.get(m)
            if dev and dev in self.blacklist:
                continue
            why = self.lab_unsafe(m, p, f)
            if why:
                self.log("analyst", f"Labor ${sym} nicht gekauft: {why}")
                continue
            mcap = f[0]
            info = {"liq": max(fnum((p.get("liquidity") or {}).get("usd")), mcap * 0.8), "mcap": mcap,
                    "age_min": (t - self.first_seen.get(m, t)) / 60, "ch_h1": 0, "lab_prob": round(prob, 3)}
            self.source[m] = {"frisch": "Frisch-Labor", "regel": "Labor-Regel"}.get(kind, "Spaet-Labor")
            if kind == "regel":
                self.log("analyst", f"Labor-Regel ${sym}: {f[1]:,.0f} $ Volumen 5 min, {f[8]:.1f} Kaeufer je Verkaeufer, Kurs {f[5]:+.0f}%", "pass")
            else:
                self.log("analyst", f"Labor-Pick ${sym} ({what}): {prob:.0%} Chance", "pass")
            self.buy(p, info)
            with self.lock:
                if m in self.positions:
                    self.positions[m]["max_hold_min"] = c.get("hold_min", c.get("horizon_min", 30)) if kind in ("frisch", "regel") else c.get("late_horizon_h", 6) * 60
                    if c.get("no_runner", True):
                        self.positions[m]["no_runner"] = True  # frische Coins: Rest nicht als Laeufer liegen lassen (VIBESCHOOL/Doggie gerugged)
                    if c.get("stop_pct"):
                        self.positions[m]["stop_pct"] = c["stop_pct"]  # frische Coins zucken in Sekunden um 15 % -> weiterer Stop
                    lab_open += 1

    def lab_unsafe(self, m, p, f):
        """Gelernt 15.-16.12.: dieselben Rug-Pruefungen, die nach dem Kauf Alarm schlagen, schon VOR dem Labor-Kauf machen.
        Ausserdem: auf der Pump.fun-Kurve faellt der Kurs beim Abverkauf in einem Ruck (Stop -25 % -> verkauft bei -77 %)."""
        c = self.cfg.get("fresh_lab", {})
        if f[10] and not c.get("allow_bonding_curve", True):
            return "noch auf der Pump.fun-Kurve (Kurs faellt dort in einem Ruck, Stop greift nicht)"
        cc = self.copycat_of(p)
        if cc:
            return f"Nachahmer von gemeldetem Rug ${cc}"
        avg_t, n_t = self.avg_trade_usd(p)
        min_avg = self.cfg["analyst"].get("min_avg_trade_usd")
        if min_avg and n_t >= 300 and avg_t < min_avg:
            return f"Fake-Handel (${avg_t:.1f} pro Trade bei {n_t:.0f} Trades/1h)"
        if c.get("rugcheck_before_buy", True):
            rc = self.rugcheck(m) or {}
            supply = fnum((rc.get("token") or {}).get("supply"))
            insider = 100 * sum(fnum(n.get("currentHolding")) for n in rc.get("insiderNetworks") or []) / supply if supply else 0
            if rc.get("rugged"):
                return "RugCheck meldet Rug"
            lim = self.cfg["risk"].get("rugwatch", {}).get("max_insider_pct", 15)
            if insider > lim:
                return f"Insider halten {insider:.0f}%"
        return None

    def lab_insights(self, m):
        out = []
        if not m:
            return out
        for i, (name, unit) in enumerate(self.LAB_FEATURES):
            best = None
            for b in range(len(m["edges"][i]) + 1):
                n = m["up"][i][b] + m["no"][i][b]
                if n >= 15:
                    rate = m["up"][i][b] / n
                    if not best or rate > best[0]:
                        best = (rate, b, n)
            if best and best[0] >= 1.5 * m["base"]:
                e = m["edges"][i]
                out.append({"feature": name, "unit": unit, "from": e[best[1] - 1] if best[1] > 0 else None,
                            "to": e[best[1]] if best[1] < len(e) else None, "rate": round(best[0], 3), "n": best[2]})
        return sorted(out, key=lambda x: -x["rate"])[:6]

    def lab_view(self):
        c = self.cfg.get("fresh_lab", {})
        if not c.get("enabled") or self.chain != "solana":
            return None
        with self.lock:
            last = [s for s in self.lab_samples if s.get("label")][-c.get("train_window", 3000):]
            counts = {k: sum(1 for s in last if s["label"] == k) for k in ("hoch", "seitwaerts", "tot")}
            late = self.late_samples[-c.get("train_window", 3000):]
            late_up = sum(1 for s in late if s["label"] == "spaet hoch")
            m, lm = self.lab_model, self.late_model
            ps, lps = self.lab_pick_stats(), self.lab_pick_stats(self.late_samples)
            picks = sorted([x for x in self.lab_samples if x.get("pick")][-8:] + [dict(x, late=True) for x in self.late_samples if x.get("pick")][-8:]
                           + [dict(x, late=True) for x in self.late_pending.values() if x.get("pick")], key=lambda x: -x["ts"])[:10]
            return {
                "observed": len(last), "pending": len(self.lab_pending), "counts": counts,
                "base": m["base"] if m else (counts["hoch"] / len(last) if last else 0),
                "ready": bool(m), "min_samples": c.get("min_samples", 150), "min_ups": c.get("min_ups", 15),
                "picks": ps, "min_picks": c.get("min_picks", 10), "min_pick_avg_ret": c.get("min_pick_avg_ret", 5),
                "buying": bool(c.get("buy") and self.lab_proven(self.lab_samples)),
                "insights": self.lab_insights(m),
                "late": {"observed": len(late), "pending": len(self.late_pending), "up": late_up,
                         "base": lm["base"] if lm else (late_up / len(late) if late else 0),
                         "ready": bool(lm), "min_samples": c.get("late_min_samples", 100), "min_ups": c.get("late_min_ups", 10),
                         "picks": lps, "buying": bool(c.get("buy") and self.lab_proven(self.late_samples)),
                         "insights": self.lab_insights(lm), "hours": c.get("late_horizon_h", 6), "up_pct": c.get("late_up_pct", 50),
                         "avg_hours_up": round(sum(s.get("hours", 0) for s in late if s["label"] == "spaet hoch") / late_up, 1) if late_up else None},
                "recent_picks": [{k: s.get(k) for k in ("sym", "m", "ts", "p", "label", "ret", "hi", "late")} for s in picks],
                "horizon_min": c.get("horizon_min", 30),
            }

    # ---------- Agent 6: FOMO ----------
    def fomo_counts(self):
        """mint -> (verschiedene Kaeufer, verschiedene Verkaeufer) im Zeitfenster."""
        window = self.cfg.get("fomo", {}).get("window_minutes", 10) * 60
        t = now()
        buy, sell = {}, {}
        with self.lock:
            while self.fomo_events and self.fomo_events[0][0] < t - window:
                self.fomo_events.popleft()
            for ts, mint, wallet, side in self.fomo_events:
                (buy if side > 0 else sell).setdefault(mint, set()).add(wallet)
        return {m: (len(buy.get(m, ())), len(sell.get(m, ()))) for m in set(buy) | set(sell)}

    def fomo_hot(self, n=50):
        rows = [(m, b, sl) for m, (b, sl) in self.fomo_counts().items() if b > 0]
        return sorted(rows, key=lambda r: (-r[1], r[2]))[:n]

    def parse_fomo_tx(self, tx):
        meta, msg = tx.get("meta") or {}, (tx.get("transaction") or {}).get("message") or {}
        if meta.get("err"):
            return []
        signers = {a["pubkey"] for a in msg.get("accountKeys", []) if a.get("signer")} - {FOMO_SIGNER}
        amt = lambda b: fnum((b.get("uiTokenAmount") or {}).get("uiAmount"))
        pre = {(b.get("owner"), b["mint"]): amt(b) for b in meta.get("preTokenBalances") or []}
        post = {(b.get("owner"), b["mint"]): amt(b) for b in meta.get("postTokenBalances") or []}
        out = []
        for owner, mint in set(pre) | set(post):
            if owner not in signers or mint in IGNORE_TOKENS:
                continue
            d = post.get((owner, mint), 0) - pre.get((owner, mint), 0)
            if d:
                out.append((mint, owner, 1 if d > 0 else -1))
        return out

    def fomo_poll(self):
        c = self.cfg["fomo"]
        url = c.get("rpc_url", "https://api.mainnet-beta.solana.com")
        opts = {"limit": 100}
        if self.fomo_last_sig:
            opts["until"] = self.fomo_last_sig
        sigs = rpc_call(url, "getSignaturesForAddress", [FOMO_SIGNER, opts]).get("result") or []
        if not sigs:
            return
        self.fomo_last_sig = sigs[0]["signature"]
        self.fomo_stats["tx_seen"] += len(sigs)
        # Oeffentliche RPCs sind limitiert -> nur die neuesten N Trades pro Runde im Detail lesen
        for sg in [x for x in sigs if not x.get("err")][: c.get("tx_per_cycle", 15)]:
            if self.stop_event.is_set():
                return
            try:
                r = rpc_call(url, "getTransaction", [sg["signature"], {
                    "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(3)
                    continue
                raise
            tx = r.get("result")
            if tx:
                self.fomo_stats["tx_parsed"] += 1
                ts = tx.get("blockTime") or now()
                for mint, wallet, side in self.parse_fomo_tx(tx):
                    with self.lock:
                        self.fomo_events.append((ts, mint, wallet, side))
                    self.fomo_stats["wallets"].add(wallet)
            time.sleep(c.get("rpc_delay_s", 0.4))

    def fomo_loop(self):
        c = self.cfg.get("fomo", {})
        if not c.get("enabled") or self.chain != "solana":  # FOMO handelt auf Solana
            return
        self.log("fomo", "beobachtet FOMO-Trades on-chain")
        last_report = 0
        while not self.stop_event.is_set():
            try:
                self.fomo_poll()
                hot = self.fomo_hot(3)
                if hot and now() - last_report > 120:
                    last_report = now()
                    txt = ", ".join(f"${self.symbols.get(m, m[:4] + '…')} {b} Kaeufer" for m, b, _ in hot)
                    self.log("fomo", f"FOMO-Nutzer kaufen gerade: {txt}")
            except urllib.error.HTTPError as e:
                if e.code == 413:
                    self.fomo_last_sig = None  # Abstand zur letzten Signatur zu gross -> neu ansetzen
                elif e.code != 429:
                    self.errors += 1
                    self.log("fomo", f"RPC-Fehler {e.code}", "error")
            except Exception as e:
                self.errors += 1
                self.log("fomo", f"Fehler: {e}", "error")
            self.stop_event.wait(c.get("poll_interval_s", 15))

    def live_price_loop(self):
        """Kurse offener Positionen jede Sekunde von Jupiter: Kontostand, Charts und Seite laufen live.
        Kauf/Verkauf-Regeln prueft weiter risk(); hier wird nur der Kurs aktualisiert."""
        c = self.cfg.get("jupiter", {})
        if self.chain != "solana" or not c.get("enabled", True) or not c.get("live_prices", True) or not c.get("live_loop", True):
            return
        blocks = {}
        slot, slot_at, dex_at = 0, 0, 0
        rpc = self.cfg.get("holder_rules", {}).get("rpc_url") or self.cfg.get("fomo", {}).get("rpc_url", "https://api.mainnet-beta.solana.com")
        while not self.stop_event.wait(c.get("live_loop_s", 1)):
            with self.lock:
                tokens = list(self.positions)
            if not tokens:
                continue
            if now() - slot_at >= 5:  # aktueller Block der Chain: daran sieht man, ob Jupiter einen alten Kurs liefert
                slot_at = now()
                try:
                    slot = int((rpc_call(rpc, "getSlot", [], timeout=4) or {}).get("result") or slot)
                except Exception:
                    pass
            d = {}
            try:
                for i in range(0, len(tokens), 50):
                    d.update(http_json("https://lite-api.jup.ag/price/v3?ids=" + ",".join(tokens[i:i + 50]), timeout=4) or {})
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self.stop_event.wait(15)
                continue
            except Exception:
                continue
            t = now()
            stale = set(tokens) - set(d)
            with self.lock:
                out = {}
                for m, v in d.items():
                    if not isinstance(v, dict):
                        continue
                    px, blk = fnum(v.get("usdPrice")), int(fnum(v.get("blockId")))
                    if slot and blk and blk < slot - c.get("stale_slots", 150):
                        stale.add(m)  # Jupiter haengt fuer diesen Coin (Kurs ueber ~1 min alt) -> DexScreener nehmen
                        continue
                    if px <= 0 or blk < blocks.get(m, 0):
                        continue  # aeltere Antwort eines anderen Jupiter-Servers
                    blocks[m] = blk
                    out[m] = px
                    pos = self.positions.get(m)
                    if not pos:
                        continue
                    ref = pos.get("dex_price") or pos["last_price"]
                    if not 0.7 < px / max(ref, 1e-30) < 1.3:
                        # weicht stark von DexScreener ab: kurzer Ausreisser -> ignorieren. Bleibt Jupiter (frischer Block)
                        # 5 s lang dabei, haengt DexScreener (alter Pool-Kurs) -> Jupiter ist der echte Kurs
                        if t - pos.setdefault("jup_off_since", t) < c.get("jup_trust_after_s", 5):
                            continue
                        pos["dex_price"] = px
                    pos.pop("jup_off_since", None)
                    pos["last_price"] = px
                    pos["jup_at"] = t
                    pos["peak_price"] = max(pos["peak_price"], px)
                    h = pos.setdefault("hist", [])
                    if not h or t - h[-1][0] >= 1:
                        h.append([t, px])
                self.jup_prices.update(out)
                self.jup_prices_at = t
                pairs = {m: self.positions[m].get("pair") for m in stale if m in self.positions and self.positions[m].get("pair")}
            if pairs and now() - dex_at >= c.get("dex_fallback_s", 2):
                # Ersatz fuer haengende Jupiter-Kurse: Pool-Kurs von DexScreener alle 2 s (nur fuer diese Coins -> eine Quelle je Coin)
                dex_at = now()
                by_pair = self.fetch_by_pair(pairs.values())
                with self.lock:
                    for m, pa in pairs.items():
                        pos, pd = self.positions.get(m), by_pair.get(pa)
                        px = fnum((pd or {}).get("priceUsd"))
                        if not pos or px <= 0:
                            continue
                        pos["last_price"] = pos["dex_price"] = px
                        pos["dex_live_at"] = now()
                        pos["peak_price"] = max(pos["peak_price"], px)
                        mc_ = fnum(pd.get("marketCap") or pd.get("fdv"))
                        if mc_ > 0:
                            pos["last_mcap"], pos["mc_ratio"] = mc_, mc_ / px
                        h = pos.setdefault("hist", [])
                        if not h or now() - h[-1][0] >= 1:
                            h.append([now(), px])
            self.record_equity()

    def risk_loop(self):
        while not self.stop_event.is_set():
            try:
                self.risk()
                if now() - getattr(self, "_last_save", 0) >= 10:
                    self._last_save = now()
                    self.save_state()
            except Exception as e:
                self.errors += 1
                self.log("system", f"Risk-Schleife: {e}", "error")
            self.stop_event.wait(self.cfg["risk_interval_s"])

    def start(self):
        if self.cfg.get("manual_only"):  # Chain nur fuer Kaeufe von Hand: kein Scout, nur Kurse/Verkaeufe der gehaltenen Coins
            threading.Thread(target=self.risk_loop, daemon=True).start()
            return
        for fn in (self.scout_loop, self.risk_loop, self.fomo_loop, self.stream_loop, self.chart_watch_loop, self.hot_loop, self.after_exit_loop,
                   self.wallet_watch_loop, self.live_price_loop):
            threading.Thread(target=fn, daemon=True).start()
        if os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_TOKEN") and self is self.family[0]:
            threading.Thread(target=self.github_reports_loop, daemon=True).start()

    def report_rug(self, token, who="dir"):
        """Coin von Hand als Rug melden: Dev-Wallet sperren und offene Position sofort verkaufen. -> Text fuer die Antwort."""
        token = (token or "").strip()
        if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}|0x[0-9a-fA-F]{40}", token):
            return False, "Das ist keine gueltige Coin-Adresse."
        if self is self.family[0]:  # Coin einer anderen Chain -> deren Bot meldet ihn
            evm = token.startswith("0x")
            for other in self.family[1:]:
                if token in other.positions or (evm and self.chain == "solana" and other.chain != "solana"):
                    return other.report_rug(token, who)
        with self.lock:
            pos = self.positions.get(token)
            sym = pos["symbol"] if pos else token[:6]
            if pos:
                self.rug_alarm[token] = f"von {who} als Rug gemeldet"  # Risk verkauft beim naechsten Durchlauf (1 s)
        dev = self.creator_of(token)
        msg = f"${sym}: " + ("Position wird sofort verkauft. " if pos else "keine offene Position. ")
        if dev:
            added = dev_blacklist_add(self.blacklist_path, dev, {"symbol": sym, "name": (pos or {}).get("name"), "token": token, "chain": self.chain,
                                                                  "ts": now(), "reason": f"von {who} als Rug gemeldet"})
            msg += f"Dev-Wallet {dev[:6]}...{dev[-4:]} " + ("gesperrt." if added else "war schon gesperrt.")
        else:
            msg += "Dev-Wallet nicht gefunden (RugCheck kennt den Coin nicht)."
        self.log("analyst", f"RUG GEMELDET {msg}", "warn")
        return True, msg

    def manual_buy(self, token, usd, who="dir"):
        """Kauf von Hand (Issue "KAUF <Adresse> <Dollar>"): fester Betrag, normale Ausstiegsregeln danach."""
        token = (token or "").strip()
        if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}|0x[0-9a-fA-F]{40}", token):
            return False, "Das ist keine gueltige Coin-Adresse."
        if self is self.family[0] and token.startswith("0x"):
            # EVM-Adresse (Base, Ethereum, BNB, Monad, Robinhood, Hyperliquid ...): Chain ueber DexScreener finden
            try:
                pairs = (http_json(f"{DEX}/latest/dex/tokens/{token}") or {}).get("pairs") or []
            except Exception as e:
                return False, f"DexScreener nicht erreichbar ({e})."
            pairs = [x for x in pairs if (x.get("baseToken") or {}).get("address", "").lower() == token.lower()]
            if not pairs:
                return False, "Coin auf DexScreener nicht gefunden."
            best = max(pairs, key=lambda x: fnum((x.get("liquidity") or {}).get("usd")))
            ch = best.get("chainId")
            other = next((b for b in self.family if b.chain == ch), None) or self.add_manual_chain(ch)
            return other.manual_buy(best["baseToken"]["address"], usd, who)
        p = self.fetch_pairs([token]).get(token)
        if not p:
            return False, "Coin auf DexScreener nicht gefunden."
        sym = p["baseToken"].get("symbol", "?")
        mcap = fnum(p.get("marketCap") or p.get("fdv"))
        created = fnum(p.get("pairCreatedAt")) / 1000
        info = {"liq": fnum((p.get("liquidity") or {}).get("usd")) or mcap * 0.8, "mcap": mcap,
                "age_min": (now() - created) / 60 if created else 1e9, "ch_h1": 0, "size_usd": usd}
        with self.lock:
            self.source[token] = "Von Hand"
            self.cooldown.pop(token, None)
        self.log("sniper", f"KAUF VON HAND ({who}): ${sym} fuer {usd:,.0f} $", "buy")
        with self.lock:
            c0 = (self.positions.get(token) or {}).get("cost_usd")
        self.buy(p, info)
        with self.lock:
            pos = self.positions.get(token)
            if pos and pos.get("mc_ratio"):
                mcap = pos["last_price"] * pos["mc_ratio"]  # echter Marktwert (Jupiter-Kurs), nicht der evtl. alte DexScreener-Wert
        if pos and c0 is not None:
            if pos["cost_usd"] <= c0 + 0.01:
                return False, f"${sym}: Nachkauf nicht ausgefuehrt (siehe Log)."
            return True, (f"${sym} fuer {pos['cost_usd'] - c0:,.2f} $ nachgekauft bei {mcap:,.0f} $ Marktwert. "
                          f"Jetzt {pos['cost_usd']:,.2f} $ drin, Durchschnitts-Einstieg neu berechnet.")
        if not pos:
            return False, f"${sym}: Kauf nicht ausgefuehrt (siehe Log)."
        with self.lock:
            pos["hold"] = True  # von Hand gekauft -> halten, kein Stop-Loss/Take-Profit
        return True, f"${sym} fuer {pos['cost_usd']:,.2f} $ gekauft bei {mcap:,.0f} $ Marktwert. " + ("Ab +20 % wird alle 2,5 min ein Stueck (15-30 %) verkauft, unter -50 % alles, oder per Issue \"VERKAUF <Adresse>\"." if self.cfg.get("manual_exit", {}).get("enabled", True) else "Der Bot verkauft ihn NICHT selbst - nur wenn du auf Verkaufen tippst.")

    def add_manual_chain(self, chain, start=True):
        """Weitere Chain nur fuer Kaeufe von Hand anlegen (gleiche Kasse). Wird gespeichert und beim Start wieder angelegt."""
        sub_cfg = json.loads(json.dumps(self.cfg))
        sub_cfg.update(chain=chain, extra_chains=[], manual_only=True)
        sub = Bot(sub_cfg, chain_state_path(self.state_path, chain), CHAIN_NAMES.get(chain, chain))
        self.join_chain(sub)
        if start:
            sub.start()
            self.log("system", f"Neue Chain fuer Kaeufe von Hand: {CHAIN_NAMES.get(chain, chain)}")
        return sub

    def owner_of(self, token):
        """(Bot, Adresse) der Familie, der die Position haelt (EVM-Adressen ohne Gross/Klein). Sonst (self, token)."""
        for b in self.family:
            for k in list(b.positions):
                if k == token or (token.startswith("0x") and k.lower() == token.lower()):
                    return b, k
        return self, token

    def trade_events(self, p):
        """Kaeufe/Verkaeufe einer Position fuer die Seite: [Zeit, Name, Preis, Dollar (+Kauf/-Verkauf), Menge].
        Aeltere Eintraege ohne Betrag werden aus den geschlossenen Teilverkaeufen ergaenzt."""
        ev = p.get("events") or [[p["opened_at"], "Kauf", p.get("first_entry_price") or p["entry_price"], p.get("first_cost")]]
        out = []
        for e in ev:
            e = list(e) + [None] * (5 - len(e))
            if e[3] is None and not re.match(r"(Kauf|Nachkauf|Dip)", str(e[1])):
                c = next((c for c in reversed(self.closed[-400:]) if c.get("partial") and c["token"] == p.get("token")
                          and abs(c["closed_at"] - e[0]) < 3), None)
                if c:
                    e[3] = -c["proceeds_usd"]
                    e[4] = c["cost_usd"] / p["entry_price"] if p.get("entry_price") else None
            out.append(e[:5])
        return sorted(out, key=lambda e: e[0])[-200:]

    def manual_sell(self, token, who="dir", usd=None):
        """Verkauf von Hand (Issue "VERKAUF <Adresse> [Dollar]"): ganze Position, oder nur fuer <Dollar> verkaufen."""
        token = (token or "").strip()
        b, token = self.owner_of(token)
        if b is not self:
            return b.manual_sell(token, who, usd)
        if usd:
            with self.lock:
                pos = self.positions.get(token)
                if not pos:
                    return False, "Keine offene Position mit dieser Adresse."
                value = pos["qty"] * pos["last_price"]
                if usd < value * 0.97:
                    pnl = self.sell_part(token, pos, usd / value, f"Teilverkauf von Hand ({usd:,.0f} $)", f"{usd:,.0f} $ verkauft")
                    so = pos.get("scale_out") or {}
                    if so.get("qty0"):
                        so["sold_pct"] = round((1 - pos["qty"] / so["qty0"]) * 100)
                    sym, rest = pos["symbol"], pos["qty"] * pos["last_price"]
            if usd < value * 0.97:
                self.log("banker", f"TEILVERKAUF VON HAND ${sym}: {usd:,.0f} $ ({pnl:+,.2f} $ Gewinn), Rest {rest:,.0f} $", "win" if pnl >= 0 else "loss")
                self.save_state()
                return True, f"${sym}: fuer {usd:,.0f} $ verkauft ({pnl:+,.2f} $ Gewinn). Noch {rest:,.0f} $ drin, der Rest bleibt."
        with self.lock:
            pos = self.positions.get(token)
            self.cooldown[token] = now() + 24 * 3600
        if not pos:
            return False, "Keine offene Position mit dieser Adresse (24 h Kaufsperre gesetzt)."
        self.sell(token, f"Verkauf von Hand ({who})")
        last = next((c for c in reversed(self.closed) if c["token"] == token), None)
        return True, f"${pos['symbol']} verkauft" + (f": {last['pnl_usd']:+.2f} $ ({last['pnl_pct']:+.1f}%)" if last else "") + ", 24 h Kaufsperre."

    def manual_scale_out(self, token, steps=10, minutes=10):
        """Langsam verkaufen (Issue "LANGSAM <Adresse> [Stuecke] [Minuten]"): alle x Minuten ein gleich grosses Stueck."""
        token = (token or "").strip()
        b, token = self.owner_of(token)
        if b is not self:
            return b.manual_scale_out(token, steps, minutes)
        steps, minutes = int(min(max(steps, 2), 50)), float(min(max(minutes, 1), 240))
        with self.lock:
            pos = self.positions.get(token)
            if not pos:
                return False, "Keine offene Position mit dieser Adresse."
            pos["hold"] = True  # waehrenddessen keine automatischen Ausstiege
            pos["scale_out"] = {"steps": steps, "every_s": minutes * 60, "done": 0, "next": now(), "manual": True}
            sym = pos["symbol"]
        self.log("banker", f"LANGSAM ${sym}: wird in {steps} Stuecken alle {minutes:g} min verkauft", "info")
        return True, (f"${sym} wird jetzt langsam verkauft: {steps} gleich grosse Stuecke, alle {minutes:g} min eins "
                      f"(fertig in ca. {(steps - 1) * minutes / 60:.1f} h). Das erste Stueck geht sofort raus.")

    def github_reports_loop(self):
        """Auf GitHub (Actions): Rug-Meldungen von der Handy-Seite kommen als Issue "RUG <Adresse>".
        Nur Meldungen des Repo-Besitzers zaehlen; danach antwortet der Bot im Issue und schliesst es."""
        repo, tok = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
        owner = repo.split("/")[0].lower()
        api = f"https://api.github.com/repos/{repo}/issues"

        def call(url, data=None, method="GET"):
            req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, method=method,
                                         headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                                                  "User-Agent": "grokbot-paper/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode() or "null")

        while not self.stop_event.is_set():
            try:
                for issue in call(api + "?state=open&per_page=30"):
                    title = (issue.get("title") or "").strip()
                    kind = title.upper().split(" ")[0]
                    if issue.get("pull_request") or kind not in ("RUG", "KAUF", "BUY", "VERKAUF", "SELL", "LANGSAM", "EINZAHLEN", "DEPOSIT"):
                        continue
                    if (issue.get("user") or {}).get("login", "").lower() != owner:
                        continue  # fremde Meldungen ignorieren (oeffentliches Repo)
                    text = title + " " + (issue.get("body") or "")
                    m = re.search(r"0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44}", text)
                    rest = title.replace(m.group(0), " ") if m else title  # Zahlen (Betrag, Stuecke) ohne die Adresse lesen
                    if kind in ("EINZAHLEN", "DEPOSIT"):
                        amt = re.search(r"(\d+(?:[.,]\d+)?)\s*(k)?", title[len(kind):].replace(".", "").replace(",", "."), re.I)
                        ok, msg = self.deposit(float(amt.group(1)) * (1000 if amt.group(2) else 1) if amt else 0)
                    elif kind == "RUG":
                        ok, msg = self.report_rug(m.group(0) if m else "", "dir (Handy)")
                    elif kind == "LANGSAM":
                        nums = [float(x) for x in re.findall(r"\b(\d+)\b", rest)]
                        ok, msg = self.manual_scale_out(m.group(0) if m else "", *(nums[:2] or [10, 10]))
                    elif kind in ("VERKAUF", "SELL"):
                        amt = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(k)?\s*(?:\$|usd|dollar)?\s*$", rest.strip(), re.I)
                        usd = float(amt.group(1).replace(",", ".")) * (1000 if amt.group(2) else 1) if amt else None
                        ok, msg = self.manual_sell(m.group(0) if m else "", usd=usd)
                    else:
                        amt = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(?:\$|usd|dollar)?\s*$", rest.strip(), re.I)
                        usd = float(amt.group(1).replace(",", ".")) if amt else 500.0
                        ok, msg = self.manual_buy(m.group(0) if m else "", usd)
                    call(f"{api}/{issue['number']}/comments", {"body": ("✅ " if ok else "⚠️ ") + msg}, "POST")
                    call(f"{api}/{issue['number']}", {"state": "closed"}, "PATCH")
            except Exception as e:
                self.log("system", f"Rug-Meldungen von GitHub nicht lesbar: {e}", "error")
            self.stop_event.wait(self.cfg.get("issue_poll_s", 8))  # KAUF/VERKAUF schnell ausfuehren

    # ---------- Dashboard-Daten ----------
    def snapshot(self):
        """Dashboard-Daten; bei mehreren Chains alles zusammen (eine Kasse, alle Positionen, alle Trades)."""
        snap = self.own_snapshot()
        if self is not self.family[0] or len(self.family) == 1:
            return snap
        snap["chains"] = [b.chain for b in self.family]
        for other in self.family[1:]:
            o = other.own_snapshot()
            snap["positions"] = sorted(snap["positions"] + o["positions"], key=lambda x: -x["pnl_pct"])
            snap["closed"] = sorted(snap["closed"] + o["closed"], key=lambda t: -t.get("closed_at", 0))[:30]
            snap["activity"] = sorted(snap["activity"] + o["activity"], key=lambda a: -a["ts"])[:120]
            for k in ("trades", "wins", "losses", "partials", "realized_pnl", "errors", "scan_rate_min"):
                if isinstance(snap.get(k), (int, float)) and isinstance(o.get(k), (int, float)):
                    snap[k] += o[k]
            for k, v in (o.get("stats") or {}).items():
                if isinstance(v, (int, float)) and isinstance(snap["stats"].get(k), (int, float)):
                    snap["stats"][k] += v
                elif isinstance(v, dict) and isinstance(snap["stats"].get(k), dict):
                    for kk, vv in v.items():
                        if isinstance(vv, (int, float)):
                            snap["stats"][k][kk] = snap["stats"][k].get(kk, 0) + vv
        return snap

    def deposit(self, usd, who="dir"):
        """Einzahlung (Issue "EINZAHLEN <Dollar>"): Spielgeld ins Cash, offene Positionen bleiben, Startkapital waechst mit."""
        if not 1 <= usd <= 10_000_000:
            return False, "Betrag ungueltig (1 bis 10 Mio $)."
        with self.lock:
            self.cash += usd
            self.wallet.setdefault("deposits", []).append([now(), round(usd, 2)])
            cash = self.cash
        self.log("system", f"EINZAHLUNG ({who}): +{usd:,.2f} $ - Cash jetzt {cash:,.2f} $, Positionen bleiben", "info")
        self.save_state()
        return True, f"{usd:,.2f} $ eingezahlt. Cash jetzt {cash:,.2f} $, alle Positionen bleiben offen."

    def deposits_total(self):
        return sum(d[1] for d in self.wallet.get("deposits", []))

    def live_snapshot(self):
        """Kleiner Live-Stand fuer den Sekundentakt der Handy-Seite (ein paar hundert Byte statt ~300 KB):
        Kontostand und je Position Preis/Wert. Den Rest holt die Seite alle paar Sekunden ueber /api/state."""
        with self.lock:
            pos = {}
            for b in self.family:
                for t, p in b.positions.items():
                    pos[t] = [p["last_price"], p["qty"] * p["last_price"], p["cost_usd"], p.get("realized_usd", 0),
                              p["entry_price"], p["peak_price"], p.get("mc_ratio")]
            return {"now": now(), "equity": self.equity(), "cash": self.cash, "vault": self.vault, "p": pos}

    def own_snapshot(self):
        with self.lock:
            eq = self.equity()
            start = self.cfg["start_balance_usd"] + self.deposits_total()  # Einzahlungen zaehlen zum eingesetzten Geld
            full = [t for t in self.closed if not t.get("partial")]
            wins = [t for t in full if t["pnl_usd"] >= 0]
            positions = []
            for p in self.positions.values():
                val = p["qty"] * p["last_price"]
                positions.append({
                    "symbol": p["symbol"], "url": p.get("url"), "cost_usd": p["cost_usd"], "value_usd": val,
                    "pnl_pct": (p["last_price"] / p["entry_price"] - 1) * 100,
                    "peak_pct": (p["peak_price"] / p["entry_price"] - 1) * 100,
                    "held_min": (now() - p["opened_at"]) / 60,
                    "entry_mcap": p.get("entry_mcap") or (p.get("info") or {}).get("mcap"),
                    "last_mcap": p["last_price"] * p["mc_ratio"] if p.get("mc_ratio") else p.get("last_mcap") or (p.get("entry_mcap") or (p.get("info") or {}).get("mcap") or 0) * p["last_price"] / p["entry_price"],
                    "mc_ratio": p.get("mc_ratio"),
                    "entry_price": p["entry_price"], "adds": p.get("adds", 0) + p.get("dip_adds", 0), "dip_adds": p.get("dip_adds", 0), "partial_done": p.get("partial_done", False),
                    "partial_level": p.get("partial_level", 1 if p.get("partial_done") else 0), "realized_usd": p.get("realized_usd", 0), "hold": bool(p.get("hold")),
                    # insgesamt eingesetzt (wie in der App): noch drin + Einsatz der schon verkauften Stuecke
                    "invested_usd": p["cost_usd"] + sum(c["cost_usd"] for c in self.closed[-400:] if c.get("partial") and c["token"] == p.get("token") and c.get("opened_at") == p["opened_at"]),
                    "scale": [p["scale_out"].get("done", 0), p["scale_out"]["steps"], p["scale_out"].get("next", 0)] if p.get("scale_out") else None,
                    "sold_pct": p["scale_out"].get("sold_pct", 0) if (p.get("scale_out") or {}).get("min_pnl") is not None else None,
                    "hist": downsample(p.get("hist") or [], 900),
                    "entry_hist": p.get("entry_hist") or [[p["opened_at"], p.get("first_entry_price") or p["entry_price"]]],
                    "events": self.trade_events(p),
                    "token": p["token"], "pair": p.get("pair"), "chart": (p.get("info") or {}).get("chart"), "chain": self.chain,
                })
            hist = self.equity_history[-600:]
            ranges = self.equity_ranges()
            return {
                "mode": "PAPER", "now": now(), "started_at": self.started_at,
                "start_balance": start, "equity": eq, "cash": self.cash, "deposits": self.deposits_total(),
                "vault": self.vault, "vault_log": self.wallet.get("vault_log", [])[-300:],
                "multiple": eq / start if start else 0, "goal": self.cfg["goal_multiple"],
                "trades": len(full), "wins": len(wins), "losses": len(full) - len(wins),
                "partials": len(self.closed) - len(full),
                "realized_pnl": sum(t["pnl_usd"] for t in self.closed),
                "stats": self.stats, "analyst_view": self.analyst_view, "errors": self.errors,
                "positions": sorted(positions, key=lambda x: -x["pnl_pct"]),
                "closed": self.closed[-150:][::-1],
                "activity": list(self.activity)[:120],
                "last_msg": self.last_msg,
                "blacklist": {"count": len(self.blacklist),
                              "recent": sorted(({"wallet": w, **v} for w, v in self.blacklist.items()),
                                               key=lambda x: -x.get("ts", 0))[:8]},
                "chain": self.chain,
                "scan_rate_min": self.run_seen / max((now() - self.run_started) / 60, 1),
                "fomo": {
                    "enabled": bool(self.cfg.get("fomo", {}).get("enabled")),
                    "tx_seen": self.fomo_stats["tx_seen"], "tx_parsed": self.fomo_stats["tx_parsed"],
                    "wallets": len(self.fomo_stats["wallets"]),
                    "hot": [{"mint": m, "symbol": self.symbols.get(m), "buyers": b, "sellers": sl} for m, b, sl in self.fomo_hot(8)],
                },
                "equity_history": hist, "equity_ranges": ranges, "pf_hot": self.pf_hot_view,
                "wallets": {"watch": (self.cfg.get("watch_wallets") or {}).get("wallets", {}) if self.chain == "solana" else {},
                            "until": (self.cfg.get("watch_wallets") or {}).get("until"),
                            "trades": [dict(t, symbol=t.get("symbol") or self.symbols.get(t["mint"])) for t in self.ww_trades[-30:]][::-1]},
                "lab": self.lab_view(),
                "config": self.cfg,
            }


def export_snapshot(bot, path):
    """Dashboard-Daten als Datei (fuer die Handy-Seite auf GitHub Pages)."""
    snap = bot.snapshot()
    snap["static_export"] = True
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, path)


def chain_state_path(state_path, chain):
    return os.path.splitext(state_path)[0] + f"_{chain}.json"


def build_bot(cfg, state_path):
    """Hauptbot (cfg["chain"]) plus weitere Chains aus cfg["extra_chains"], alle mit einer gemeinsamen Kasse."""
    bot = Bot(cfg, state_path)
    for chain in cfg.get("extra_chains") or []:
        sub_cfg = json.loads(json.dumps(cfg))
        sub_cfg["chain"] = chain
        sub_cfg["extra_chains"] = []
        sub = Bot(sub_cfg, chain_state_path(state_path, chain), CHAIN_NAMES.get(chain, chain))
        bot.join_chain(sub)
    for chain in bot.manual_chains:  # Chains, auf denen von Hand gekauft wurde (z. B. Base)
        if chain not in [b.chain for b in bot.family]:
            bot.add_manual_chain(chain, start=False)
    return bot


def start_all(bot):
    for b in bot.family:
        b.start()


def save_all(bot):
    for b in bot.family:
        b.save_state()


def run_headless(cfg, state_path, args):
    """Laeuft ohne Tastatur und Webserver eine feste Zeit, schreibt regelmaessig Stand und Dashboard-Daten."""
    bot = build_bot(cfg, state_path)
    start_all(bot)
    if args.serve_port:
        # Live-Stand fuer die Handy-Seite (ueber einen Tunnel nach aussen, siehe Workflow): nur lesen
        Handler.bot, Handler.read_only = bot, True
        srv = ThreadingHTTPServer(("127.0.0.1", args.serve_port), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"  Live-Stand auf http://127.0.0.1:{args.serve_port}/api/state", flush=True)
    end = now() + args.minutes * 60
    print(f"  Grok Bot (PAPER) laeuft ohne Bildschirm fuer {args.minutes:.0f} Minuten", flush=True)
    try:
        while now() < end:
            time.sleep(min(args.export_every, max(end - now(), 0.1)))
            try:
                save_all(bot)
                if args.export:
                    export_snapshot(bot, args.export)
            except Exception as e:  # ein Fehler beim Speichern darf den Lauf nicht beenden
                bot.log("system", f"Speichern fehlgeschlagen: {e}", "error")
    except KeyboardInterrupt:
        pass
    finally:
        bot.stop_event.set()
        save_all(bot)
        if args.export:
            export_snapshot(bot, args.export)
        print("Lauf beendet, Stand gespeichert.", flush=True)


def setup_currency(cfg):
    """Startkapital in Euro erlauben; Anzeige in Euro mit aktuellem EZB-Kurs (Fallback: Wert aus config.json)."""
    rate = cfg.get("usd_pro_eur", 1.115)
    try:
        rate = fnum(http_json("https://api.frankfurter.dev/v1/latest?base=EUR&symbols=USD", timeout=8)["rates"]["USD"], rate)
    except Exception:
        pass
    cfg["usd_pro_eur"] = rate
    if cfg.get("start_kapital_eur"):
        cfg["start_balance_usd"] = round(cfg["start_kapital_eur"] * rate, 2)
    print(f"  Kurs: 1 EUR = {rate:.4f} USD", flush=True)


class Handler(BaseHTTPRequestHandler):
    bot = None
    read_only = False  # GitHub Actions: oeffentlich ueber einen Tunnel erreichbar -> nur Stand lesen, nichts ausloesen

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, gz=False):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")  # Handy-Seite auf GitHub Pages liest den Live-Stand
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Browser hat die Verbindung geschlossen (z. B. App-Wechsel auf dem iPhone)

    def do_GET(self):
        if self.path.startswith("/api/live"):
            self.send(200, json.dumps(self.bot.live_snapshot(), separators=(",", ":")).encode(), "application/json")
        elif self.path.startswith("/api/state"):
            body = json.dumps(self.bot.snapshot(), separators=(",", ":")).encode()
            if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                self.send(200, gzip.compress(body, 5), "application/json", gz=True)  # ~6x kleiner: Handy-Netz schafft den Sekundentakt
            else:
                self.send(200, body, "application/json")
        elif self.path in ("/", "/index.html"):
            with open(os.path.join(STATIC_DIR, "index.html"), "rb") as f:
                self.send(200, f.read(), "text/html; charset=utf-8")
        else:
            self.send(404, b"not found", "text/plain")


    def do_POST(self):
        if self.read_only:
            self.send(403, b"read only", "text/plain")
        elif self.path.startswith("/api/rug"):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                token = json.loads(self.rfile.read(min(n, 4096)) or b"{}").get("token", "")
            except Exception:
                token = ""
            ok, msg = self.bot.report_rug(token)
            self.send(200 if ok else 400, json.dumps({"ok": ok, "msg": msg}).encode(), "application/json")
        else:
            self.send(404, b"not found", "text/plain")


def main():
    ap = argparse.ArgumentParser(description="Grok Bot - Paper-Trading fuer Solana-Memecoins")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reset", action="store_true", help="state.json loeschen und neu starten")
    ap.add_argument("--config", default=CONFIG_PATH, help="andere Einstellungsdatei, z. B. config_abschluss.json")
    ap.add_argument("--rug", metavar="COIN_ADRESSE", help="Coin als Rug melden: Dev-Wallet sperren und Bot beenden")
    ap.add_argument("--headless", action="store_true", help="ohne Tastatur/Webserver laufen (z. B. GitHub Actions)")
    ap.add_argument("--minutes", type=float, default=55, help="mit --headless: so viele Minuten laufen, dann speichern und beenden")
    ap.add_argument("--export", metavar="DATEI", help="Dashboard-Daten regelmaessig als JSON schreiben (z. B. docs/data/state.json)")
    ap.add_argument("--export-every", type=float, default=20, help="Sekunden zwischen zwei Exporten")
    ap.add_argument("--serve-port", type=int, default=0, help="mit --headless: Live-Stand (nur lesen) auf diesem Port anbieten")
    args = ap.parse_args()
    cfg_path = args.config if os.path.isabs(args.config) else os.path.join(HERE, args.config)
    state_path = STATE_PATH if cfg_path == CONFIG_PATH else os.path.splitext(cfg_path)[0] + "_state.json"

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # Windows-Konsole: exotische Coin-Namen nicht abstuerzen lassen
        except Exception:
            pass
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    setup_currency(cfg)
    if args.reset:
        for path in [state_path] + [chain_state_path(state_path, c) for c in cfg.get("extra_chains") or []]:
            if os.path.exists(path):
                os.remove(path)

    if args.rug:
        ok, msg = build_bot(cfg, state_path).report_rug(args.rug)
        print(msg + (" Der Bot meidet kuenftig ihre Coins und verkauft offene Positionen." if ok else ""))
        return

    if args.headless:
        run_headless(cfg, state_path, args)
        return

    while True:
        bot = build_bot(cfg, state_path)
        start_all(bot)
        Handler.bot = bot
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
        srv.handle_error = lambda request, client_address: None  # abgebrochene Verbindungen nicht ins Log
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"\n  Grok Bot (PAPER) laeuft -> http://{args.host}:{args.port}", flush=True)
        print("  Stoppen: q + Enter  ·  Neustart: j + Enter\n", flush=True)
        action = "stop"
        try:
            # Auf dem iPhone (a-Shell) kommt Strg+C oft nicht an, daher Stopp/Neustart per Eingabe
            while True:
                cmd = input().strip().lower()
                if cmd in ("q", "quit", "stop", "exit"):
                    break
                if cmd == "j":
                    print("\n  NEUSTART - Enter = Stand behalten, n + Enter = komplett neu mit Startkapital", flush=True)
                    action = "fresh" if input().strip().lower() == "n" else "restart"
                    break
        except EOFError:
            bot.stop_event.wait()  # ohne Tastatur (z. B. im Hintergrund) einfach weiterlaufen
        except KeyboardInterrupt:
            pass
        finally:
            bot.stop_event.set()
            srv.shutdown()
            srv.server_close()
            bot.save_state()
            print("Gestoppt, Stand gespeichert.", flush=True)
        if action == "stop":
            break
        if action == "fresh" and os.path.exists(state_path):
            os.remove(state_path)
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)  # geaenderte Einstellungen uebernehmen
        setup_currency(cfg)
        print("  Neustart " + ("mit frischem Startkapital" if action == "fresh" else "- Stand bleibt erhalten") + " ...", flush=True)
        time.sleep(1)


if __name__ == "__main__":
    main()
