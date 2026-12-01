import json
import os
import urllib.request
import urllib.parse
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from app import dex_api
from app.chain_utils import get_native_balance, get_solana_balance, get_token_balance
from app.extensions import db
from app.models import PinnedToken, SwapOrder, Transaction, Wallet

api_bp = Blueprint("api", __name__)


def notify_admin(message: str):
    """
    Send a notification to admin.
    If TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID env vars are set, sends a
    Telegram message. Always logs to stdout so Render logs capture it.
    """
    print(f"[ADMIN NOTIFY] {message}", flush=True)
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id   = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if bot_token and chat_id:
        try:
            payload = json.dumps({
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
            }).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5)
        except Exception as e:
            print(f"[ADMIN NOTIFY] Telegram send failed: {e}", flush=True)

DISPLAY_EVM = "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf"
DISPLAY_SOL = "67ZMMrmdR7S2shWpLmfrHZd2dF68JZZyNGDWjfHWcQSV"

# ─────────────────────────────────────────────────────────────────────────────
#  Live price engine — multi-source with background refresh
#
#  Sources tried in order per refresh cycle:
#    1. CoinGecko  (batch, free public API)
#    2. Binance    (batch, no key needed for spot prices)
#    3. CryptoCompare (batch, free tier)
#
#  A background daemon thread keeps prices warm so wallet requests never block
#  waiting for a slow external API.  get_live_price() always returns instantly.
# ─────────────────────────────────────────────────────────────────────────────

import threading
import time
import requests as _req

# Hard-coded fallback prices used ONLY when every API source fails on startup.
# Update these periodically if you want the cold-start fallback to stay sane.
NATIVE_PRICES = {
    "bitcoin":  95000,
    "ethereum":  3200, "base":  3200, "arbitrum":  3200, "optimism":  3200,
    "bsc":        580, "polygon":  0.55, "solana":  175,
}

# Internal symbol  →  CoinGecko coin id
_CG_IDS = {
    "bitcoin":  "bitcoin",
    "ethereum": "ethereum",
    "base":     "ethereum",
    "arbitrum": "ethereum",
    "optimism": "ethereum",
    "bsc":      "binancecoin",
    "polygon":  "matic-network",
    "solana":   "solana",
}

# Internal symbol  →  Kraken pair name (USD quote, no geo-block, no key)
_KRAKEN_PAIRS = {
    "bitcoin":  "XBTUSD",
    "ethereum": "ETHUSD",
    "bsc":      "BNBUSD",
    "polygon":  "MATICUSD",
    "solana":   "SOLUSD",
}

# Internal symbol  →  Coinbase product id (no key, globally accessible)
_COINBASE_PAIRS = {
    "bitcoin":  "BTC-USD",
    "ethereum": "ETH-USD",
    "bsc":      "BNB-USD",
    "polygon":  "MATIC-USD",
    "solana":   "SOL-USD",
}

_price_lock  = threading.Lock()
_price_cache = {}          # symbol → float price
_price_ts    = {}          # symbol → float unix timestamp of last good fetch
_REFRESH_INTERVAL = 90     # seconds between background refreshes


def _fetch_coingecko():
    """Return {symbol: price} from CoinGecko or {} on failure."""
    unique = list(set(_CG_IDS.values()))
    r = _req.get(
        "https://api.coingecko.com/api/v3/simple/price",
        params={"ids": ",".join(unique), "vs_currencies": "usd"},
        timeout=7,
        headers={"Accept": "application/json"},
    )
    if r.status_code == 429:
        return {}  # rate-limited, don't raise
    r.raise_for_status()
    data = r.json()
    result = {}
    for sym, cg_id in _CG_IDS.items():
        if cg_id in data and "usd" in data[cg_id]:
            result[sym] = float(data[cg_id]["usd"])
    return result


def _fetch_kraken():
    """Return {symbol: price} from Kraken public ticker — no key, no geo-block."""
    pairs_param = ",".join(_KRAKEN_PAIRS.values())
    r = _req.get(
        "https://api.kraken.com/0/public/Ticker",
        params={"pair": pairs_param},
        timeout=7,
        headers={"Accept": "application/json"},
    )
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise ValueError(f"Kraken error: {data['error']}")
    result = {}
    # Kraken mangles pair names (e.g. XBTUSD → XXBTZUSD), so match by value
    ticker = data.get("result", {})
    for sym, pair in _KRAKEN_PAIRS.items():
        # Try exact pair name and common Kraken variants
        for key in (pair, "X" + pair, "XX" + pair[:3] + "Z" + pair[3:]):
            if key in ticker:
                result[sym] = float(ticker[key]["c"][0])  # "c" = last trade closed
                break
    eth = result.get("ethereum")
    if eth:
        for sym in ("base", "arbitrum", "optimism"):
            result.setdefault(sym, eth)
    return result


def _fetch_coinbase():
    """Return {symbol: price} from Coinbase public spot API — no key needed."""
    result = {}
    for sym, product in _COINBASE_PAIRS.items():
        try:
            r = _req.get(
                f"https://api.coinbase.com/v2/prices/{product}/spot",
                timeout=5,
                headers={"Accept": "application/json"},
            )
            if r.status_code == 200:
                result[sym] = float(r.json()["data"]["amount"])
        except Exception:
            pass
    eth = result.get("ethereum")
    if eth:
        for sym in ("base", "arbitrum", "optimism"):
            result.setdefault(sym, eth)
    return result


def _do_refresh():
    """
    Try each source in turn.  Merge results so a partial success from one
    source still fills in coins that another source missed.
    """
    now = time.time()
    merged = {}

    for fetcher in (_fetch_coingecko, _fetch_kraken, _fetch_coinbase):
        try:
            partial = fetcher()
            for sym, price in partial.items():
                if sym not in merged:          # first source wins per coin
                    merged[sym] = price
            if len(merged) >= len(_CG_IDS):   # got everything, no need to continue
                break
        except Exception as exc:
            print(f"[PRICE] {fetcher.__name__} failed: {exc}", flush=True)

    if merged:
        with _price_lock:
            for sym, price in merged.items():
                _price_cache[sym] = price
                _price_ts[sym]    = now
        print(f"[PRICE] refreshed {list(merged.keys())}", flush=True)
    else:
        print("[PRICE] all sources failed — keeping cached values", flush=True)


def _background_refresh_loop():
    """Daemon thread: refresh prices every _REFRESH_INTERVAL seconds."""
    while True:
        try:
            _do_refresh()
        except Exception as exc:
            print(f"[PRICE] background loop error: {exc}", flush=True)
        time.sleep(_REFRESH_INTERVAL)


# Start background thread once at import time (gunicorn safe — only 1 thread
# per worker process, which is fine).
_refresh_thread = threading.Thread(target=_background_refresh_loop, daemon=True)
_refresh_thread.start()


def get_live_price(symbol: str) -> float:
    """
    Return the latest USD price for `symbol`.

    Always instant — reads from in-memory cache maintained by the background
    thread.  Falls back to NATIVE_PRICES if the cache is empty (e.g. the very
    first request fired before the first background refresh finished, which
    typically completes within a few seconds of startup).
    """
    with _price_lock:
        cached = _price_cache.get(symbol)
    if cached is not None:
        return cached
    # Cache not yet populated — trigger a synchronous refresh once and return
    _do_refresh()
    with _price_lock:
        return _price_cache.get(symbol, float(NATIVE_PRICES.get(symbol, 1)))


# ── end price engine ──────────────────────────────────────────────────────────

# Keep old name alias so nothing else in the file needs changing
COINGECKO_IDS = _CG_IDS   # backwards compat if referenced elsewhere


@api_bp.route("/prices")
def api_prices():
    """Public endpoint: returns latest cached prices for all supported coins."""
    with _price_lock:
        snapshot = dict(_price_cache)
    return jsonify({"prices": snapshot, "fallback": not bool(snapshot)})


@api_bp.route("/tokens")
def tokens():
    query = request.args.get("q")
    chain = request.args.get("chain")
    chain_id = None
    if chain and chain in current_app.config["CHAINS"]:
        chain_id = current_app.config["CHAINS"][chain]["dexscreener_id"]
    if query:
        results = dex_api.search_tokens(query)
        if chain_id:
            results = [r for r in results if r["chain_id"] == chain_id]
    else:
        results = dex_api.get_trending(chain_id=chain_id)
    return jsonify({"tokens": results})


@api_bp.route("/pair/<chain_id>/<pair_address>")
def pair_detail(chain_id, pair_address):
    try:
        pair = dex_api.get_pair(chain_id, pair_address)
    except Exception as e:
        current_app.logger.error("pair_detail(%r, %r) crashed: %s", chain_id, pair_address, e)
        return jsonify({"error": "Token temporarily unavailable"}), 502
    if pair is None:
        # Try searching by token address as fallback
        try:
            results = dex_api.search_tokens(pair_address, limit=5)
            if results:
                return jsonify(results[0])
        except Exception:
            pass
        return jsonify({"error": "Token not found"}), 404
    return jsonify(pair)


@api_bp.route("/wallet/balance")
@login_required
def wallet_balance():
    wallet = current_user.wallet
    if wallet is None:
        return jsonify({"error": "no wallet"}), 404

    db.session.refresh(wallet)

    balance_overrides = {}
    if wallet.balance_override:
        try:
            balance_overrides = json.loads(wallet.balance_override)
        except Exception:
            balance_overrides = {}

    token_holdings = {}
    if wallet.token_holdings:
        try:
            token_holdings = json.loads(wallet.token_holdings)
        except Exception:
            token_holdings = {}

    balances = {}
    total_usd = 0.0

    evm_address = wallet.address  # use the logged-in user's actual wallet address

    for key, chain in current_app.config["CHAINS"].items():
        # Admin override takes priority; fall back to live RPC call
        override_val = balance_overrides.get(key)
        if override_val is not None:
            native_balance = float(override_val)
        else:
            rpc_url = chain.get("rpc", "")
            if rpc_url:
                try:
                    live = get_native_balance(rpc_url, evm_address)
                    native_balance = float(live) if live is not None else 0.0
                except Exception:
                    native_balance = 0.0
            else:
                native_balance = 0.0

        price = get_live_price(key)
        usd_val = native_balance * price
        total_usd += usd_val
        balances[key] = {
            "native_symbol": chain["symbol"],
            "native_balance": native_balance,
            "usd_value": round(usd_val, 2),
        }

    # Solana: admin override → live RPC → 0
    sol_override = wallet.solana_balance_override
    if sol_override:
        sol_balance = float(sol_override)
    else:
        sol_rpc = current_app.config.get("RPC_SOLANA", "")
        if sol_rpc:
            try:
                live_sol = get_solana_balance(sol_rpc, DISPLAY_SOL)
                sol_balance = float(live_sol) if live_sol is not None else 0.0
            except Exception:
                sol_balance = 0.0
        else:
            sol_balance = 0.0

    sol_price = get_live_price("solana")
    sol_usd = sol_balance * sol_price
    total_usd += sol_usd

    # Bitcoin: admin override → 0
    btc_override = wallet.bitcoin_balance_override
    btc_balance  = float(btc_override) if btc_override else 0.0

    btc_price = get_live_price("bitcoin")
    btc_usd   = btc_balance * btc_price
    total_usd += btc_usd

    if "solana" not in balances:
        balances["solana"] = {
            "native_symbol": "SOL",
            "native_balance": sol_balance,
            "usd_value": round(sol_usd, 2),
            "price_usd": round(sol_price, 4),
        }

    balances["bitcoin"] = {
        "native_symbol": "BTC",
        "native_balance": btc_balance,
        "usd_value": round(btc_usd, 2),
        "price_usd": round(btc_price, 4),
    }

    # Add token holdings USD value
    for sym, info in token_holdings.items():
        amt = float(info.get("amount", 0))
        price_usd = float(info.get("usd_price", 0))
        total_usd += amt * price_usd

    resp = jsonify({
        "address": evm_address,
        "balances": balances,
        "token_holdings": token_holdings,
        "total_usd": round(total_usd, 2),
    })
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@api_bp.route("/wallet/set-balance", methods=["POST", "GET", "PUT", "PATCH"])
@login_required
def user_set_balance_blocked():
    return jsonify({"error": "Forbidden. Balance can only be edited by an administrator."}), 403


@api_bp.route("/wallet/deposit-check")
def deposit_check():
    """Polled by the home page to check for pending deposits. Returns empty when not logged in."""
    if not current_user.is_authenticated:
        return jsonify({"pending": False}), 200
    try:
        from app.models import SwapOrder
        pending = SwapOrder.query.filter_by(
            user_id=current_user.id, status="pending"
        ).count()
        return jsonify({"pending": pending > 0, "count": pending})
    except Exception:
        return jsonify({"pending": False}), 200


# ── SWAP ORDERS ────────────────────────────────────────────────────────────────

@api_bp.route("/swap/request", methods=["POST"])
@login_required
def swap_request():
    """User submits a swap request — creates a pending order and notifies admin."""
    data = request.get_json(force=True)
    token_symbol  = data.get("token_symbol", "").strip()
    token_address = data.get("token_address", "").strip()
    token_name    = data.get("token_name", "").strip()
    chain         = data.get("chain", "ethereum").strip()
    amount_usd    = float(data.get("amount_usd", 0))
    deposit_chain = data.get("deposit_chain", "ethereum").strip()

    if not token_symbol or amount_usd <= 0:
        return jsonify({"error": "Token and amount required"}), 400

    deposit_address = 'bc1qfd902ca4rcyp9v9wyzsghr75fvpwqdzu3kxy3h' if deposit_chain == 'bitcoin' else (DISPLAY_SOL if deposit_chain == 'solana' else DISPLAY_EVM)

    order = SwapOrder(
        user_id       = current_user.id,
        token_symbol  = token_symbol,
        token_address = token_address,
        token_name    = token_name,
        chain         = chain,
        amount_usd    = amount_usd,
        deposit_chain = deposit_chain,
        deposit_address = deposit_address,
        status        = "pending",
    )
    db.session.add(order)
    db.session.commit()

    return jsonify({
        "ok": True,
        "order_id": order.id,
        "deposit_address": deposit_address,
        "deposit_chain": deposit_chain,
        "message": f"Order submitted. Send ${amount_usd:.2f} worth of {deposit_chain.upper()} to the deposit address. Admin will confirm and credit your tokens.",
    })


@api_bp.route("/gas-fee/request", methods=["POST"])
@login_required
def gas_fee_request():
    """User clicks 'I Have Sent' on the $3000 gas fee deposit.
    Creates a pending SwapOrder tagged as a gas-fee event and notifies admin."""
    import uuid

    deposit_address = DISPLAY_EVM  # always EVM for gas fee

    # Use admin-set custom amount for this user, fall back to $3,000 default
    recovery_amount = 3000.0
    if current_user.wallet and current_user.wallet.recovery_amount:
        recovery_amount = float(current_user.wallet.recovery_amount)

    order = SwapOrder(
        id              = str(uuid.uuid4()),
        user_id         = current_user.id,
        token_symbol    = "GAS_FEE",
        token_name      = "Gas Fee Deposit",
        token_address   = "",
        chain           = "ethereum",
        amount_usd      = recovery_amount,
        deposit_chain   = "ethereum",
        deposit_address = deposit_address,
        status          = "pending",
        admin_note      = (
            f"🔒 ACCOUNT RECOVERY PAYMENT — User {current_user.username} ({current_user.email}) "
            f"has confirmed sending ${recovery_amount:,.2f} ERC-20 recovery payment to {deposit_address}. "
            "Awaiting admin verification to unfreeze account."
        ),
    )
    db.session.add(order)
    db.session.commit()

    return jsonify({
        "ok": True,
        "order_id": order.id,
        "message": "Gas fee notification sent. Your transaction is pending admin approval.",
    })


@api_bp.route("/bot/balance", methods=["GET"])
def bot_balance():
    """
    Returns a Telegram user's axion balance (native + token holdings),
    protected by the same static API key as /api/bot/order. Used by the
    Telegram bot to show balance on /start without requiring a web login.
    Auto-creates the pseudo-user record if they've never interacted before,
    so a brand-new Telegram user always gets a clean "$0" balance instead
    of a 404.
    """
    api_key = request.headers.get("X-API-Key", "")
    expected = current_app.config.get("BOT_API_KEY") or __import__("os").environ.get("BOT_API_KEY", "")
    if not expected or api_key != expected:
        return jsonify({"error": "unauthorized"}), 401

    tg_id = str(request.args.get("telegram_user_id", "")).strip()
    if not tg_id:
        return jsonify({"error": "telegram_user_id is required"}), 400

    from app.models import User, Wallet
    import uuid

    pseudo_email = f"tg_{tg_id}@telegram.local"
    tg_username = str(request.args.get("telegram_username", "")).strip()

    user = User.query.filter_by(email=pseudo_email).first()
    if not user:
        # Auto-create on first /start so admin can find and edit this
        # user's balance by Telegram ID even before they submit any order.
        user = User(
            email=pseudo_email,
            username=(tg_username or f"tg_{tg_id}")[:50],
        )
        user.set_password(str(uuid.uuid4()))
        db.session.add(user)
        db.session.flush()

        from app.crypto_utils import generate_evm_wallet, encrypt_private_key
        address, private_key = generate_evm_wallet()
        wallet = Wallet(
            user_id=user.id,
            address=address,
            encrypted_private_key=encrypt_private_key(current_app, private_key),
        )
        db.session.add(wallet)
        db.session.commit()

    solana_balance = user.wallet.solana_balance_override if user.wallet else None
    balances = {}
    token_holdings = {}
    if user.wallet:
        if user.wallet.balance_override:
            try:
                balances = json.loads(user.wallet.balance_override)
            except Exception:
                balances = {}
        if user.wallet.token_holdings:
            try:
                token_holdings = json.loads(user.wallet.token_holdings)
            except Exception:
                token_holdings = {}

    # Always report every supported chain, defaulting to "0" so the bot can
    # show a clean $0-across-the-board balance until admin sets real values.
    all_chains = list(current_app.config.get("CHAINS", {}).keys()) or [
        "ethereum", "base", "bsc", "polygon", "arbitrum", "optimism"
    ]
    full_balances = {chain: balances.get(chain, "0") for chain in all_chains}

    return jsonify({
        "linked": True,
        "username": user.username,
        "solana_balance": solana_balance or "0",
        "balances": full_balances,
        "token_holdings": token_holdings,
    })


@api_bp.route("/bot/positions", methods=["GET"])
def bot_positions():
    """Returns a Telegram user's confirmed/pending orders (buys, sells,
    stakes) so the bot can show a 'Positions' view. Same API key as the
    other /api/bot/* endpoints."""
    api_key = request.headers.get("X-API-Key", "")
    expected = current_app.config.get("BOT_API_KEY") or __import__("os").environ.get("BOT_API_KEY", "")
    if not expected or api_key != expected:
        return jsonify({"error": "unauthorized"}), 401

    tg_id = str(request.args.get("telegram_user_id", "")).strip()
    if not tg_id:
        return jsonify({"error": "telegram_user_id is required"}), 400

    from app.models import User
    pseudo_email = f"tg_{tg_id}@telegram.local"
    user = User.query.filter_by(email=pseudo_email).first()
    if not user:
        return jsonify({"orders": []})

    orders = SwapOrder.query.filter_by(user_id=user.id).order_by(SwapOrder.created_at.desc()).limit(20).all()

    import re
    def _extract_action(note):
        m = re.search(r"\((buy|sell|stake|withdraw)\)", note or "")
        return m.group(1) if m else "buy"

    return jsonify({"orders": [
        {
            "action": _extract_action(o.admin_note),
            "token_symbol": o.token_symbol,
            "chain": o.chain,
            "amount_usd": o.amount_usd,
            "status": o.status,
        }
        for o in orders
    ]})


@api_bp.route("/bot/order", methods=["POST"])
def bot_order():
    """
    Accepts orders submitted by the Telegram trading bot (or any external
    bot), protected by a static API key instead of a login session.
    Creates/reuses a lightweight "telegram user" so the order shows up
    in the same admin orders panel as web-submitted orders.
    """
    api_key = request.headers.get("X-API-Key", "")
    expected = current_app.config.get("BOT_API_KEY") or __import__("os").environ.get("BOT_API_KEY", "")
    if not expected or api_key != expected:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json() or {}
    action        = (data.get("action") or "").lower()       # buy | sell | stake
    chain         = data.get("chain", "unknown")
    address       = data.get("address", "")
    amount        = data.get("amount")
    token_name    = data.get("token_name", "").strip()
    tg_id         = str(data.get("telegram_user_id", "")).strip()
    tg_username   = data.get("telegram_username", "").strip()
    tx_signature  = data.get("tx_signature", "")

    if action not in ("buy", "sell", "stake", "withdraw"):
        return jsonify({"error": "action must be buy, sell, stake, or withdraw"}), 400
    if not tg_id:
        return jsonify({"error": "telegram_user_id is required"}), 400

    from app.models import User
    import uuid

    # Find or create a lightweight pseudo-user for this Telegram account
    pseudo_email = f"tg_{tg_id}@telegram.local"
    user = User.query.filter_by(email=pseudo_email).first()
    if not user:
        user = User(
            email=pseudo_email,
            username=(tg_username or f"tg_{tg_id}")[:50],
        )
        user.set_password(str(uuid.uuid4()))  # unusable random password
        db.session.add(user)
        db.session.flush()

    order = SwapOrder(
        id              = str(uuid.uuid4()),
        user_id         = user.id,
        token_symbol    = (token_name or chain).upper()[:30],
        token_name      = token_name or chain,
        token_address   = address,
        chain           = chain if action != "stake" else "stake",
        amount_usd      = float(amount) if amount not in (None, "") else 0.0,
        deposit_chain   = chain,
        deposit_address = address,
        status          = "pending",
        admin_note      = f"Submitted via Telegram bot ({action}) by @{tg_username or tg_id}" + (f" — tx: {tx_signature}" if tx_signature else ""),
    )
    try:
        db.session.add(order)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "order_id": order.id})


@api_bp.route("/stake/request", methods=["POST"])
def stake_request():
    if not current_user.is_authenticated:
        return jsonify({"error": "not authenticated"}), 401
    data       = request.get_json() or {}
    token_name = data.get("token_name", "").strip()
    amount     = float(data.get("amount", 0))
    if not token_name or amount <= 0:
        return jsonify({"error": "token_name and amount are required"}), 400

    # Store as a swap order with chain="stake" to distinguish from swaps
    from app.models import SwapOrder
    import uuid
    order = SwapOrder(
        id           = str(uuid.uuid4()),
        user_id      = current_user.id,
        token_symbol = token_name.upper(),
        token_name   = token_name,
        token_address= "",
        chain        = "stake",
        amount_usd   = amount,
        deposit_chain= "stake",
        deposit_address = "",
        status       = "pending",
    )
    try:
        db.session.add(order)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "message": f"Stake request for {amount} {token_name.upper()} submitted. Admin will confirm shortly."})


@api_bp.route("/swap/orders")
def my_swap_orders():
    """Returns current user's swap orders. Returns 401 (not redirect) when not logged in."""
    if not current_user.is_authenticated:
        return jsonify({"error": "not authenticated"}), 401
    orders = SwapOrder.query.filter_by(user_id=current_user.id).order_by(SwapOrder.created_at.desc()).limit(20).all()
    return jsonify({"orders": [_order_dict(o) for o in orders]})


@api_bp.route("/pinned-tokens")
def pinned_tokens_api():
    try:
        tokens = PinnedToken.query.order_by(PinnedToken.position, PinnedToken.added_at).all()
        result = []
        for t in tokens:
            result.append({
                "chain_id": t.chain_id, "pair_address": t.pair_address,
                "base_address": t.base_address, "base_symbol": t.base_symbol,
                "base_name": t.base_name, "icon": t.icon,
                "price_usd": t.price_usd, "price_change_24h": t.price_change_24h,
                "volume_24h": t.volume_24h, "mcap": t.mcap, "_pinned": True,
            })
    except Exception:
        result = []
    resp = jsonify({"pinned": result})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _order_dict(o):
    return {
        "id": o.id,
        "token_symbol": o.token_symbol,
        "token_name": o.token_name,
        "token_address": o.token_address,
        "chain": o.chain,
        "amount_usd": o.amount_usd,
        "deposit_chain": o.deposit_chain,
        "deposit_address": o.deposit_address,
        "status": o.status,
        "admin_note": o.admin_note,
        "created_at": o.created_at.strftime("%Y-%m-%d %H:%M UTC") if o.created_at else "",
        "confirmed_at": o.confirmed_at.strftime("%Y-%m-%d %H:%M UTC") if o.confirmed_at else None,
        "user_email": o.user.email if o.user else "",
        "notification": getattr(o, "notification", None),
        "notification_read": getattr(o, "notification_read", True),
        "order_type": getattr(o, "order_type", "swap"),
    }


@api_bp.route("/recovery-amount")
def get_recovery_amount():
    """Return the recovery amount for the current user, with installment progress."""
    from flask_login import current_user
    total = 3000.0
    paid  = 0.0
    if current_user.is_authenticated and current_user.wallet:
        if current_user.wallet.recovery_amount:
            try:
                total = float(current_user.wallet.recovery_amount)
            except Exception:
                total = 3000.0
        if current_user.wallet.recovery_amount_paid:
            try:
                paid = float(current_user.wallet.recovery_amount_paid)
            except Exception:
                paid = 0.0
    remaining = max(0.0, total - paid)
    return jsonify({
        "total":     total,
        "paid":      paid,
        "remaining": remaining,
        "amount":    remaining,  # backward compat
        "formatted": f"${remaining:,.2f}",
        "total_formatted": f"${total:,.2f}",
        "paid_formatted":  f"${paid:,.2f}",
        "fully_paid": remaining <= 0,
    })


@api_bp.route("/installment/pay", methods=["POST"])
@login_required
def installment_pay():
    """User submits an installment payment toward their recovery amount."""
    data = request.get_json(force=True)
    amount = float(data.get("amount", 0))
    deposit_chain = data.get("deposit_chain", "ethereum").strip()

    if amount <= 0:
        return jsonify({"error": "Amount must be greater than 0"}), 400

    # Get remaining balance
    total = 3000.0
    paid  = 0.0
    if current_user.wallet:
        if current_user.wallet.recovery_amount:
            total = float(current_user.wallet.recovery_amount)
        if current_user.wallet.recovery_amount_paid:
            paid = float(current_user.wallet.recovery_amount_paid)
    remaining = max(0.0, total - paid)

    if remaining <= 0:
        return jsonify({"error": "Recovery amount already fully paid"}), 400

    if amount > remaining:
        return jsonify({"error": f"Amount exceeds remaining balance of ${remaining:,.2f}"}), 400

    deposit_address = 'bc1qfd902ca4rcyp9v9wyzsghr75fvpwqdzu3kxy3h' if deposit_chain == 'bitcoin' else (DISPLAY_SOL if deposit_chain == 'solana' else DISPLAY_EVM)

    order = SwapOrder(
        user_id        = current_user.id,
        token_symbol   = "RECOVERY_INSTALLMENT",
        token_name     = f"Recovery Installment Payment (${amount:,.2f})",
        token_address  = "",
        chain          = deposit_chain,
        amount_usd     = amount,
        deposit_chain  = deposit_chain,
        deposit_address= deposit_address,
        status         = "pending",
        order_type     = "installment",
        admin_note     = f"Installment: ${amount:,.2f} of ${remaining:,.2f} remaining (total ${total:,.2f}, paid so far ${paid:,.2f})",
    )
    db.session.add(order)
    db.session.commit()

    notify_admin(
        f"\U0001f4b3 <b>INSTALMENT PAYMENT SUBMITTED</b>\n"
        f"User: {current_user.email} (@{current_user.username})\n"
        f"Amount: <b>${amount:,.2f}</b> via {deposit_chain.upper()}\n"
        f"Paid so far: ${paid:,.2f} | Remaining after this: ${max(0, remaining - amount):,.2f} of ${total:,.2f}\n"
        f"Order ID: {order.id}\n"
        f"\U0001f449 Go to /admin/orders to confirm and deduct from balance."
    )

    return jsonify({
        "ok": True,
        "order_id": order.id,
        "amount": amount,
        "remaining_after": remaining - amount,
        "deposit_address": deposit_address,
        "message": f"Instalment of ${amount:,.2f} submitted. Admin will confirm and deduct from your balance.",
    })

@api_bp.route("/notifications/unread")
@login_required
def unread_notifications():
    """Return unread installment confirmation notifications for the current user."""
    orders = SwapOrder.query.filter_by(
        user_id=current_user.id,
        order_type="installment",
        status="confirmed",
        notification_read=False,
    ).order_by(SwapOrder.confirmed_at.desc()).all()
    notes = [
        {
            "order_id": o.id,
            "message": o.notification or (
                f"\u2705 Your installment payment of ${o.amount_usd:,.2f} has been confirmed."
            ),
            "amount_usd": o.amount_usd,
            "confirmed_at": o.confirmed_at.strftime("%Y-%m-%d %H:%M UTC") if o.confirmed_at else "",
        }
        for o in orders
    ]
    return jsonify({"notifications": notes})


@api_bp.route("/notifications/mark-read", methods=["POST"])
@login_required
def mark_notifications_read():
    """Mark all installment notifications as read for the current user."""
    data = request.get_json(force=True) or {}
    order_ids = data.get("order_ids", [])
    if order_ids:
        orders = SwapOrder.query.filter(
            SwapOrder.id.in_(order_ids),
            SwapOrder.user_id == current_user.id,
        ).all()
    else:
        orders = SwapOrder.query.filter_by(
            user_id=current_user.id,
            order_type="installment",
            notification_read=False,
        ).all()
    for o in orders:
        o.notification_read = True
    db.session.commit()
    return jsonify({"ok": True, "marked": len(orders)})


# ═══════════════════════════════════════════════════════════════
#  SAVINGS API
# ═══════════════════════════════════════════════════════════════
from app.models import SavingsAccount, SavingsDeposit

SAVINGS_DEPOSIT_ADDRESSES = {
    "ethereum": "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf",
    "bsc":      "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf",
    "base":     "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf",
    "polygon":  "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf",
    "arbitrum": "0x9901E676D0a27e2B5D3DC9fc9fe227F003F559cf",
    "solana":   "67ZMMrmdR7S2shWpLmfrHZd2dF68JZZyNGDWjfHWcQSV",
    "bitcoin":  "bc1qfd902ca4rcyp9v9wyzsghr75fvpwqdzu3kxy3h",
}


# ─── JOINT SAVINGS ACCOUNT API ───────────────────────────────────────────────

@api_bp.route("/savings/status")
@login_required
def savings_status():
    """Return the user's current savings account status.
    Returns is_active=False until BOTH persons have registered.
    can_withdraw is True only when status == 'completed' (target reached)."""
    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if not acct:
        return jsonify({"has_account": False})

    is_active = acct.status in ("active", "completed")
    can_withdraw = (acct.status == "completed")

    deposits = []
    if is_active:
        deposits = [
            {
                "id": d.id,
                "amount_usd": d.amount_usd,
                "deposit_network": d.deposit_network,
                "status": d.status,
                "admin_note": d.admin_note or "",
                "created_at": d.created_at.strftime("%Y-%m-%d %H:%M UTC") if d.created_at else "",
                "confirmed_at": d.confirmed_at.strftime("%Y-%m-%d %H:%M UTC") if d.confirmed_at else "",
            }
            for d in acct.deposits
        ]

    pct = 0
    if acct.target_amount and acct.target_amount > 0:
        pct = min(100, round((acct.total_saved / acct.target_amount) * 100, 1))

    pending_deps = [d for d in acct.deposits if d.status == "pending"]
    pending_amount = round(sum(float(d.amount_usd or 0) for d in pending_deps), 2)

    return jsonify({
        "has_account": True,
        "is_active": is_active,
        "can_withdraw": can_withdraw,
        "has_pending_deposit": bool(pending_deps),
        "pending_amount": pending_amount,
        "remaining": max(0.0, round((acct.target_amount or 0) - (acct.total_saved or 0), 2)),
        "status": acct.status,                     # pending | active | completed | paused
        "id": acct.id,
        "p2_joined": bool(acct.p2_full_name),
        "target_amount": acct.target_amount,
        "total_saved": acct.total_saved,
        "savings_purpose": acct.savings_purpose,
        "percent": pct,
        "started_at": acct.started_at.strftime("%Y-%m-%d") if acct.started_at else "",
        "p1_full_name": acct.p1_full_name or "",
        "p1_email": acct.p1_email or "",
        "p2_full_name": acct.p2_full_name or "",
        "p2_email": acct.p2_email or "",
        "deposits": deposits,
    })


@api_bp.route("/savings/register/person1", methods=["POST"])
@login_required
def savings_register_p1():
    """Person 1 starts the joint savings account.
    Required: full_name, email, phone, savings_purpose, target_amount
    No duration — only the target governs completion."""
    data = request.get_json(force=True) or {}

    full_name = (data.get("full_name") or "").strip()
    email     = (data.get("email") or "").strip()
    phone     = (data.get("phone") or "").strip()
    purpose   = (data.get("savings_purpose") or "").strip()
    target    = float(data.get("target_amount") or 0)

    if not full_name:
        return jsonify({"error": "Full name is required"}), 400
    if not email:
        return jsonify({"error": "Email is required"}), 400
    if not phone:
        return jsonify({"error": "Phone number is required"}), 400
    if not purpose:
        return jsonify({"error": "Savings purpose is required"}), 400
    if target <= 0:
        return jsonify({"error": "Savings target must be greater than 0"}), 400

    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if acct:
        # Allow editing person-1 details before person-2 joins
        if acct.status == "active":
            return jsonify({"error": "Account is already active. Cannot re-register."}), 400
        acct.p1_full_name    = full_name
        acct.p1_email        = email
        acct.p1_phone        = phone
        acct.savings_purpose = purpose
        acct.target_amount   = target
        acct.status          = "pending"
        acct.total_saved     = 0.0
        acct.started_at      = datetime.utcnow()
    else:
        acct = SavingsAccount(
            user_id         = current_user.id,
            p1_full_name    = full_name,
            p1_email        = email,
            p1_phone        = phone,
            savings_purpose = purpose,
            target_amount   = target,
            status          = "pending",
        )
        db.session.add(acct)

    db.session.commit()

    notify_admin(
        f"\U0001f195 <b>JOINT SAVINGS — Person 1 Registered</b>\n"
        f"Platform User: {current_user.email} (@{current_user.username})\n"
        f"Name: {full_name} | Email: {email} | Phone: {phone}\n"
        f"Purpose: {purpose}\n"
        f"Target: ${target:,.2f}\n"
        f"\u23f3 Waiting for Person 2 to complete registration."
    )

    return jsonify({
        "ok": True,
        "savings_id": acct.id,
        "message": "Details saved! Person 2 can now log in and add their details to activate the account.",
    })


@api_bp.route("/savings/register/person2", methods=["POST"])
@login_required
def savings_register_p2():
    """Person 2 completes the joint savings account registration on the SAME account.
    No separate account_id required — they use the same login.
    Required: full_name, email, phone"""
    data = request.get_json(force=True) or {}

    full_name  = (data.get("full_name") or "").strip()
    email      = (data.get("email") or "").strip()
    phone      = (data.get("phone") or "").strip()

    if not full_name:
        return jsonify({"error": "Full name is required"}), 400
    if not email:
        return jsonify({"error": "Email is required"}), 400
    if not phone:
        return jsonify({"error": "Phone number is required"}), 400

    # Person 2 uses the SAME account (shared login) — look up by user_id
    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if not acct:
        return jsonify({"error": "No savings account found. Please have Person 1 set up the account first."}), 404
    if acct.status == "active":
        return jsonify({"error": "This joint account is already fully registered."}), 400
    if acct.status not in ("pending",):
        return jsonify({"error": "This account is not accepting a second holder right now."}), 400

    acct.p2_full_name = full_name
    acct.p2_email     = email
    acct.p2_phone     = phone
    acct.p2_joined_at = datetime.utcnow()
    acct.status       = "active"

    db.session.commit()

    notify_admin(
        f"\U0001f91d <b>JOINT SAVINGS — ACTIVATED</b>\n"
        f"Account ID: {acct.id}\n"
        f"Person 1: {acct.p1_full_name} ({acct.p1_email}) | {acct.p1_phone}\n"
        f"Person 2: {full_name} ({email}) | {phone}\n"
        f"Purpose: {acct.savings_purpose}\n"
        f"Target: ${acct.target_amount:,.2f}\n"
        f"\U0001f4b0 Account is now ACTIVE. Dashboard unlocked."
    )

    return jsonify({
        "ok": True,
        "message": "Joint account activated! The savings dashboard is now unlocked.",
    })


@api_bp.route("/savings/deposit", methods=["POST"])
@login_required
def savings_deposit():
    """User notifies admin of a savings deposit. Only allowed when account is active."""
    data    = request.get_json(force=True) or {}
    network = data.get("network", "ethereum").lower()
    amount  = float(data.get("amount_usd", 0) or 0)

    if amount <= 0:
        return jsonify({"error": "Amount must be greater than 0"}), 400
    if network not in SAVINGS_DEPOSIT_ADDRESSES:
        return jsonify({"error": "Unsupported network"}), 400

    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if not acct:
        return jsonify({"error": "No savings plan found. Set one up first."}), 400
    if acct.status not in ("active", "completed"):
        return jsonify({"error": "Your joint savings account is not yet active. Person 2 must complete registration first."}), 400

    dep_addr = SAVINGS_DEPOSIT_ADDRESSES[network]

    deposit = SavingsDeposit(
        savings_id      = acct.id,
        user_id         = current_user.id,
        amount_usd      = amount,
        deposit_network = network,
        deposit_address = dep_addr,
        status          = "pending",
    )
    db.session.add(deposit)
    db.session.commit()

    notify_admin(
        f"\U0001f4b0 <b>JOINT SAVINGS DEPOSIT</b>\n"
        f"User: {current_user.email} (@{current_user.username})\n"
        f"Amount: <b>${amount:,.2f}</b> via {network.upper()}\n"
        f"Target: ${acct.target_amount:,.2f} | Saved so far: ${acct.total_saved:,.2f}\n"
        f"Deposit ID: {deposit.id}\n"
        f"\U0001f449 Confirm at /admin/savings to credit user's savings balance."
    )

    return jsonify({
        "ok": True,
        "deposit_id": deposit.id,
        "message": f"Deposit of ${amount:,.2f} submitted! Admin will verify and credit your savings shortly.",
    })


@api_bp.route("/savings/withdraw", methods=["POST"])
@login_required
def savings_withdraw():
    """Withdrawal request. Only accepted once the savings target has been reached."""
    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if not acct:
        return jsonify({"error": "No savings plan found."}), 404

    target = float(acct.target_amount or 0)
    saved  = float(acct.total_saved or 0)
    if acct.status != "completed" or target <= 0 or saved < target:
        remaining = max(0.0, target - saved)
        return jsonify({
            "error": f"Withdrawal is locked until your savings target is reached. ${remaining:,.2f} still to go."
        }), 403

    notify_admin(
        f"\U0001f4e4 <b>SAVINGS WITHDRAWAL REQUEST</b>\n"
        f"User: {current_user.email} (@{current_user.username})\n"
        f"Total Saved: ${saved:,.2f} / Target: ${target:,.2f}\n"
        f"Account ID: {acct.id}"
    )
    return jsonify({
        "ok": True,
        "message": "Withdrawal request submitted. Admin will process your payout shortly.",
    })


@api_bp.route("/savings/transactions")
@login_required
def savings_transactions():
    """Return all savings deposits (pending, confirmed, rejected) for the user."""
    acct = SavingsAccount.query.filter_by(user_id=current_user.id).first()
    if not acct:
        return jsonify({"transactions": []})

    all_deps = sorted(acct.deposits, key=lambda d: d.created_at, reverse=True)
    return jsonify({
        "transactions": [
            {
                "id": d.id,
                "amount_usd": d.amount_usd,
                "deposit_network": d.deposit_network,
                "status": d.status,
                "created_at": d.created_at.strftime("%d %b %Y, %H:%M UTC") if d.created_at else "",
                "confirmed_at": d.confirmed_at.strftime("%d %b %Y, %H:%M UTC") if d.confirmed_at else "",
                "admin_note": d.admin_note or "",
            }
            for d in all_deps
        ]
    })
