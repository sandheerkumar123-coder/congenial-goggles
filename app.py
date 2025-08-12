# dhan_oco_app.py
import streamlit as st
import requests
import time
import threading
from typing import Tuple, Optional

st.set_page_config(page_title="Dhan OCO (Auto-Cancel) — Safe 0.5s", layout="centered")

st.title("📈 Dhan OCO Order App — Auto-Cancel (0.5s polling)")

# -------------------------
# User Inputs (UI)
# -------------------------
access_token = st.text_input("🔑 Dhan Access Token (paste each session)", type="password")
stock_name = st.text_input("📄 Stock Name or Symbol (e.g. Vodafone Idea, IDEA)")
order_side = st.selectbox("🔁 Primary Side (the side you expect to execute first)", ["BUY", "SELL"])
order_type = st.selectbox("📜 Entry Order Type", ["LIMIT", "MARKET"])
entry_price = st.number_input("💰 Entry Price (for LIMIT only)", min_value=0.0, format="%.4f")
sl_percent = st.number_input("🛑 Stop Loss % (from entry)", min_value=0.01, format="%.2f", value=1.0)
target_percent = st.number_input("🎯 Target % (from entry)", min_value=0.01, format="%.2f", value=1.0)
quantity = st.number_input("📦 Quantity", min_value=1, step=1, value=1)
product_type = st.selectbox("📦 Product Type", ["INTRADAY"])  # keep limited as requested
validity = st.selectbox("⏱ Validity", ["DAY"])

# Advanced / safety toggles
poll_interval = 0.5  # fixed as requested (seconds)
simulated_delay_between_orders = 0.08  # small gap to avoid identical timestamps (practical simultaneity)

# Status area
status_placeholder = st.empty()
log_box = st.empty()

# prevent multiple clicks
if 'running' not in st.session_state:
    st.session_state.running = False

# -------------------------
# Helpers: API wrappers
# -------------------------
def log(msg: str):
    """Append message to visible log and console."""
    ts = time.strftime("%H:%M:%S")
    try:
        prev = log_box.text_area("Log", value="", height=300)
    except Exception:
        prev = ""
    # update text_area with latest messages (prepend timestamp)
    # to avoid re-render complexity, we just write newest message below
    status_placeholder.text(f"{ts} | {msg}")
    print(f"{ts} | {msg}")

def get_security_details(token: str, query: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Query Dhan instrument search endpoint.
    Returns (securityId, exchangeSegment, displayName) or (None, None, None)
    """
    url = "https://api.dhan.co/v1/instruments/search"
    headers = {"accept": "application/json", "access-token": token}
    params = {"query": query}
    try:
        r = requests.get(url, headers=headers, params=params, timeout=8)
        if r.status_code == 200:
            arr = r.json()
            if isinstance(arr, list) and len(arr) > 0:
                # pick the best match: first result
                d = arr[0]
                sid = str(d.get("securityId") or d.get("securityIdStr") or d.get("id") or "")
                seg = d.get("exchangeSegment") or d.get("exchange") or d.get("segment")
                name = d.get("displayName") or d.get("securityName") or d.get("symbol")
                return sid, seg, name
        else:
            log(f"Search API returned {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log(f"Search API error: {e}")
    return None, None, None

def place_order(token: str, trans_type: str, security_id: str, exch_segment: str,
                ord_type: str, price: float, qty: int, product_type: str, validity: str) -> dict:
    """
    Place order. Returns parsed JSON (or dict with 'error').
    Handles basic retries on transient errors.
    """
    url = "https://api.dhan.co/v1/orders"
    payload = {
        "transactionType": trans_type,
        "exchangeSegment": exch_segment,
        "securityId": security_id,
        "orderType": ord_type,
        "quantity": int(qty),
        "price": float(price) if ord_type == "LIMIT" else 0,
        "productType": product_type,
        "validity": validity
    }
    headers = {"Content-Type": "application/json", "access-token": token}
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=10)
            if r.status_code in (200, 201):
                return r.json()
            elif r.status_code == 429:
                # rate limit: backoff
                backoff = 1 + attempt * 2
                log(f"429 rate-limited on place_order, backing off {backoff}s")
                time.sleep(backoff)
                continue
            else:
                # return raw response to display error
                return {"error": f"status:{r.status_code}", "body": r.text}
        except Exception as e:
            log(f"place_order error (attempt {attempt+1}): {e}")
            time.sleep(0.5 + attempt)
    return {"error": "failed_after_retries"}

def get_order_status(token: str, order_id: str) -> Optional[str]:
    """
    Get single order status. Returns status string or None.
    """
    url = f"https://api.dhan.co/v1/orders/{order_id}"
    headers = {"accept": "application/json", "access-token": token}
    try:
        r = requests.get(url, headers=headers, timeout=8)
        if r.status_code == 200:
            resp = r.json()
            # common keys: "orderStatus" or similar
            status = resp.get("orderStatus") or resp.get("status") or resp.get("order_status")
            return status
        elif r.status_code == 429:
            # caller will handle rate-limits, return special token
            return "RATE_LIMIT"
        else:
            log(f"get_order_status {order_id} -> HTTP {r.status_code}")
    except Exception as e:
        log(f"get_order_status error: {e}")
    return None

def cancel_order(token: str, order_id: str) -> dict:
    url = f"https://api.dhan.co/v1/orders/{order_id}"
    headers = {"accept": "application/json", "access-token": token}
    try:
        r = requests.delete(url, headers=headers, timeout=8)
        if r.status_code in (200, 204):
            # successful cancel may return empty body or JSON
            try:
                return r.json()
            except Exception:
                return {"ok": True}
        else:
            return {"error": f"status:{r.status_code}", "body": r.text}
    except Exception as e:
        return {"error": str(e)}

# -------------------------
# OCO Execution (threaded to keep UI responsive)
# -------------------------
def run_oco_flow(token: str, stock: str, primary_side: str, ord_type: str,
                 entry_price_val: float, sl_pct: float, tgt_pct: float,
                 qty: int, prod_type: str, valid: str):
    try:
        st.session_state.running = True
        log("Starting OCO flow...")
        # 1) find security
        sid, seg, display = get_security_details(token, stock)
        if not sid or not seg:
            log("❌ Could not find securityId/exchangeSegment. Check token & stock name.")
            st.session_state.running = False
            return

        log(f"Found: {display} | securityId={sid} | segment={seg}")

        # compute prices
        if ord_type == "MARKET":
            # we'll send price 0 for market as per Dhan usage (already in helper)
            entry_price_to_send = 0
            # For SL/target, we need numeric reference — use last entered entry_price_val to compute percentages
            base_price = entry_price_val if entry_price_val > 0 else 0.0
        else:
            entry_price_to_send = round(entry_price_val, 4)
            base_price = entry_price_to_send

        sl_price = round(base_price * (1 - sl_pct / 100), 4) if base_price else 0
        tgt_price = round(base_price * (1 + tgt_pct / 100), 4) if base_price else 0

        # Decide which side is primary first (user-chosen)
        primary = primary_side.upper()
        opposite = "SELL" if primary == "BUY" else "BUY"

        # Place both orders:
        # If primary is BUY -> place BUY at entry (or market), and place SELL at target price.
        # Also need to place the SL as an order traditionally done via opposite side? (We implement as two sides: entry and opposite as target)
        # Implementation: Place entry order (primary) and place opposite (to exit) at target. SL handling: we rely on opposite order being a stop / limit if supported.
        # NOTE: Dhan may have advanced OCO endpoints — here we implement with two simple orders and cancellation logic.
        log("Placing primary order...")
        primary_resp = place_order(token, primary, sid, seg, ord_type, entry_price_to_send, qty, prod_type, valid)
        log(f"Primary response: {primary_resp}")

        # small practical simultaneity gap
        time.sleep(simulated_delay_between_orders)

        # Determine price to place opposite exit:
        # If primary is BUY => opposite SELL at target_price (LIMIT)
        # If primary is SELL => opposite BUY at target_price (LIMIT)
        opp_price = tgt_price if target_percent > 0 else 0
        # For safety: if market entry and target price computed 0, do not place opposite at price 0 -> place MARKET
        opp_order_type = "LIMIT" if opp_price > 0 else "MARKET"
        log("Placing opposite order...")
        opposite_resp = place_order(token, opposite, sid, seg, opp_order_type, opp_price, qty, prod_type, valid)
        log(f"Opposite response: {opposite_resp}")

        # Extract order IDs (robustly)
        def extract_id(resp):
            if not isinstance(resp, dict):
                return None
            return resp.get("orderId") or resp.get("orderIdStr") or resp.get("id") or resp.get("order_id")
        primary_id = extract_id(primary_resp)
        opposite_id = extract_id(opposite_resp)

        if not primary_id or not opposite_id:
            log("❌ One or both orders did not return orderId. Aborting monitoring.")
            st.session_state.running = False
            return

        log(f"Monitoring orders: primary_id={primary_id} opposite_id={opposite_id}")

        # Monitor loop with safe polling interval and backoff on 429
        backoff_counter = 0
        while True:
            if not st.session_state.running:
                log("Stopped by user.")
                break

            p_status = get_order_status(token, primary_id)
            o_status = get_order_status(token, opposite_id)

            # handle rate-limit signal
            if p_status == "RATE_LIMIT" or o_status == "RATE_LIMIT":
                backoff_counter += 1
                backoff = min(5, 0.5 * (2 ** backoff_counter))
                log(f"Rate limited. Backing off {backoff:.1f}s")
                time.sleep(backoff)
                continue
            backoff_counter = 0

            log(f"Status -> primary: {p_status} | opposite: {o_status}")

            # common executed states may be "EXECUTED", "COMPLETE", "FILLED"
            executed_states = {"EXECUTED", "COMPLETE", "FILLED", "TRIGGERED"}
            if p_status and p_status.upper() in executed_states:
                log(f"✅ Primary order executed ({primary}). Cancelling opposite...")
                cancel_resp = cancel_order(token, opposite_id)
                log(f"Cancel response: {cancel_resp}")
                break
            if o_status and o_status.upper() in executed_states:
                log(f"✅ Opposite order executed ({opposite}). Cancelling primary...")
                cancel_resp = cancel_order(token, primary_id)
                log(f"Cancel response: {cancel_resp}")
                break

            # If both are cancelled/expired or rejected -> stop
            terminal_states = {"CANCELLED", "REJECTED", "EXPIRED"}
            if (p_status and p_status.upper() in terminal_states) and (o_status and o_status.upper() in terminal_states):
                log("Both orders are terminal (cancelled/rejected/expired). Stopping.")
                break

            time.sleep(poll_interval)

        log("OCO flow complete.")
    except Exception as e:
        log(f"Unexpected OCO error: {e}")
    finally:
        st.session_state.running = False

# -------------------------
# UI Actions
# -------------------------
def on_place_click():
    if st.session_state.running:
        st.warning("An OCO flow is already running. Wait for it to finish or stop it first.")
        return

    if not access_token:
        st.error("Access token missing.")
        return
    if not stock_name:
        st.error("Stock name missing.")
        return
    if order_type == "LIMIT" and entry_price <= 0:
        st.error("Entry price must be > 0 for LIMIT orders.")
        return

    # Reset log/status
    status_placeholder.text("Ready. Starting OCO...")
    # Run OCO in background thread so Streamlit UI remains responsive
    threading.Thread(target=run_oco_flow, args=(
        access_token, stock_name, order_side, order_type, entry_price,
        sl_percent, target_percent, int(quantity), product_type, validity
    ), daemon=True).start()

def on_stop_click():
    if st.session_state.running:
        st.session_state.running = False
        log("Stop signal sent. Will exit monitoring loop soon.")
    else:
        st.info("No running OCO flow to stop.")

col1, col2 = st.columns(2)
with col1:
    place_btn = st.button("🚀 Place OCO Order", on_click=on_place_click)
with col2:
    stop_btn = st.button("⛔ Stop OCO Flow", on_click=on_stop_click)

st.markdown("---")
st.caption("⚠️ Note: This tool uses your access-token to call Dhan APIs. Use at your own risk. Test with a demo/small qty first.")
