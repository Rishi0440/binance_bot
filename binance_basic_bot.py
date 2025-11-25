

import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from datetime import datetime
from typing import Optional, Dict, Any, List

import requests


TESTNET_BASE = "https://testnet.binancefuture.com"
FUTURES_ORDER_ENDPOINT = "/fapi/v1/order"
FUTURES_ACCOUNT_ENDPOINT = "/fapi/v2/account"

LOG_DIR = "logs"
LOG_FILE = os.path.join(LOG_DIR, "bot.log")
ORDERS_FILE = os.path.join(LOG_DIR, "orders.json")

os.makedirs(LOG_DIR, exist_ok=True)

logger = logging.getLogger("BasicBot")
logger.setLevel(logging.DEBUG)
fh = logging.FileHandler(LOG_FILE)
fh.setLevel(logging.DEBUG)
formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
fh.setFormatter(formatter)
logger.addHandler(fh)

ch = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(formatter)
logger.addHandler(ch)



def _now_ms() -> int:
    return int(time.time() * 1000)


def _sign(query_string: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()


def _write_order_log(entry: Dict[str, Any]):
    try:
        if os.path.exists(ORDERS_FILE):
            with open(ORDERS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = []
    except Exception:
        data = []

    data.append(entry)
    with open(ORDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)


class BasicBot:
    def __init__(self, api_key: str, api_secret: str, testnet: bool = True, base_url: Optional[str] = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.testnet = testnet
        self.base_url = base_url or TESTNET_BASE
        self.session = requests.Session()
        self.session.headers.update({
            "X-MBX-APIKEY": self.api_key,
            "Content-Type": "application/x-www-form-urlencoded",
        })
        logger.info(f"Initialized BasicBot (testnet={self.testnet}) using base URL: {self.base_url}")

    def _signed_request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        params["timestamp"] = _now_ms()
        query = "&".join([f"{k}={params[k]}" for k in sorted(params)])
        signature = _sign(query, self.api_secret)
        full_query = f"{query}&signature={signature}"
        url = self.base_url + path

        logger.debug(f"Request -> {method} {url} params={params}")
        try:
            if method.upper() == "POST":
                r = self.session.post(url, data=full_query, timeout=10)
            elif method.upper() == "GET":
                r = self.session.get(url + "?" + full_query, timeout=10)
            else:
                raise ValueError("Unsupported HTTP method")

            logger.debug(f"Response status: {r.status_code} body: {r.text}")
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            logger.error(f"HTTP error during signed request: {e}")
            raise

    def place_order(self, symbol: str, side: str, order_type: str, quantity: float,
                    price: Optional[float] = None, timeInForce: Optional[str] = None,
                    reduceOnly: bool = False, closePosition: bool = False, **kwargs) -> Dict[str, Any]:
        """Place an order on USDT-M futures.
        side: 'BUY' or 'SELL'
        order_type: 'MARKET' or 'LIMIT' (or 'STOP' as extension)
        """
        side = side.upper()
        order_type = order_type.upper()

        if side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        if order_type not in ("MARKET", "LIMIT", "STOP", "TAKE_PROFIT", "STOP_MARKET"):
            raise ValueError("Unsupported order type")

        params: Dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side,
            "type": order_type,
            "quantity": quantity,
            "reduceOnly": str(reduceOnly).lower(),
            "closePosition": str(closePosition).lower(),
        }

        if order_type == "LIMIT":
            if price is None:
                raise ValueError("Limit order requires price")
            params["price"] = price
            params["timeInForce"] = timeInForce or "GTC"

        params = {k: v for k, v in params.items() if v is not None}

        logger.info(f"Placing order: {params}")
        try:
            resp = self._signed_request("POST", FUTURES_ORDER_ENDPOINT, params)
            entry = {
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "request": {"path": FUTURES_ORDER_ENDPOINT, "params": params},
                "response": resp,
            }
            _write_order_log(entry)
            logger.info(f"Order placed: {resp}")
            return resp
        except Exception as e:
            logger.exception("Failed to place order")
            entry = {
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "request": {"path": FUTURES_ORDER_ENDPOINT, "params": params},
                "error": str(e),
            }
            _write_order_log(entry)
            raise

    def get_account(self) -> Dict[str, Any]:
        try:
            resp = self._signed_request("GET", FUTURES_ACCOUNT_ENDPOINT, {})
            return resp
        except Exception as e:
            logger.exception("Failed to get account")
            raise

    def twap(self, symbol: str, side: str, total_quantity: float, parts: int = 5, duration_seconds: int = 60) -> List[Dict[str, Any]]:
        if parts <= 0:
            raise ValueError("parts must be >= 1")
        if duration_seconds < 0:
            raise ValueError("duration_seconds must be >= 0")

        per_part = total_quantity / parts
        delay = duration_seconds / max(parts - 1, 1) if parts > 1 else 0

        results = []
        logger.info(f"Starting TWAP: symbol={symbol} side={side} total_qty={total_quantity} parts={parts} duration={duration_seconds}s")
        for i in range(parts):
            logger.info(f"TWAP part {i+1}/{parts}: placing MARKET for qty={per_part}")
            try:
                r = self.place_order(symbol=symbol, side=side, order_type="MARKET", quantity=round(per_part, 8))
                results.append(r)
            except Exception as e:
                logger.exception("TWAP part failed")
                results.append({"error": str(e)})
            if i < parts - 1:
                logger.info(f"Sleeping {delay} seconds before next TWAP part")
                time.sleep(delay)
        logger.info("TWAP completed")
        return results



def parse_args():
    p = argparse.ArgumentParser(description="Simplified Binance Futures Trading Bot (Testnet)")
    p.add_argument("--api-key", required=True, help="Binance API key (testnet)")
    p.add_argument("--api-secret", required=True, help="Binance API secret (testnet)")
    p.add_argument("--base-url", default=TESTNET_BASE, help=f"Base URL (default: {TESTNET_BASE})")
    p.add_argument("--symbol", required=True, help="Trading pair symbol, e.g., BTCUSDT")
    p.add_argument("--side", required=True, choices=["BUY", "SELL", "buy", "sell"], help="BUY or SELL")
    p.add_argument("--type", required=True, choices=["MARKET", "LIMIT", "TWAP", "MARKET", "LIMIT"], help="Order type: MARKET, LIMIT or TWAP (bonus)")
    p.add_argument("--quantity", type=float, required=True, help="Quantity (in contract size / asset units)")
    p.add_argument("--price", type=float, help="Price (required for LIMIT)")
    p.add_argument("--timeInForce", choices=["GTC", "IOC", "FOK"], help="Time in force for LIMIT orders")
    p.add_argument("--parts", type=int, default=5, help="For TWAP: number of parts to split into")
    p.add_argument("--duration", type=int, default=60, help="For TWAP: duration in seconds over which to execute")
    return p.parse_args()


def main():
    args = parse_args()

    bot = BasicBot(api_key=args.api_key, api_secret=args.api_secret, testnet=True, base_url=args.base_url)

    order_type = args.type.upper()
    side = args.side.upper()

    try:
        if order_type == "MARKET":
            resp = bot.place_order(symbol=args.symbol, side=side, order_type="MARKET", quantity=args.quantity)
            print(json.dumps(resp, indent=2))
        elif order_type == "LIMIT":
            if args.price is None:
                raise SystemExit("Error: LIMIT order requires --price")
            resp = bot.place_order(symbol=args.symbol, side=side, order_type="LIMIT", quantity=args.quantity, price=args.price, timeInForce=args.timeInForce or "GTC")
            print(json.dumps(resp, indent=2))
        elif order_type == "TWAP":
            results = bot.twap(symbol=args.symbol, side=side, total_quantity=args.quantity, parts=args.parts, duration_seconds=args.duration)
            print(json.dumps(results, indent=2))
        else:
            raise SystemExit("Unsupported order type")
    except Exception as e:
        logger.exception("Execution failed")
        print("Error:", str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
