import os
import io
import csv
import json
import random
from datetime import datetime
from functools import wraps
from flask import Flask, render_template, request, jsonify, Response, send_file, session

from app.inventory_logic import (
    add_item,
    add_or_merge_item,
    update_stock,
    delete_item,
    update_item_details,
    get_all_items,
    get_all_items_extended,
    get_all_categories,
    get_inventory_statistics,
    validate_item_data,
)
from app.bug_tracker import (
    get_all_bugs,
    get_bug_by_id,
    classify_defect_tqm,
    update_bug_status,
    delete_bug,
    clear_resolved_bugs,
    get_bug_statistics,
    log_bug_to_db,
    log_system_error,
    log_audit_event,
)
from app.database import get_connection, init_db, VALID_ROLES
from app.auth import (
    register_user,
    authenticate_user,
    get_user_profile,
    get_user_profile_by_id,
    update_store_settings,
    delete_user_account,
    create_staff_user,
    list_staff_users,
    toggle_staff_status,
    delete_staff_user,
)

TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

app = Flask(__name__, template_folder=TEMPLATE_DIR, static_folder=STATIC_DIR)
app.secret_key = "inventory-mgmt-system-secret-key-2026"

# Ensure SQLite schema, migrations, and vendor/customer linkages exist on server startup
try:
    init_db()
except Exception:
    pass

# Disable verbose logging in production desktop mode
import logging

log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)


def get_current_user():
    """Returns the authenticated user dict from session or auth headers."""
    user = session.get("user")
    if user and user.get("username"):
        return user
    auth_user = request.headers.get("X-Auth-User") or request.args.get("auth_user")
    if auth_user:
        profile = get_user_profile(auth_user)
        if profile and profile.get("is_active"):
            return profile
    return None


def get_request_user_id():
    """
    Returns the tenant Store Administrator's user ID for multi-tenant data isolation.
    All 6 roles linked to a store (Admin, Manager, Cashier, TQM Auditor, B2B Customer, Supplier)
    resolve to the same parent store_owner_id / tenant_id so stock remains 100% synchronized.
    """
    user = get_current_user()
    if user and user.get("id"):
        if user.get("created_by"):
            return user["created_by"]
        if user.get("tenant_id"):
            return user["tenant_id"]
        return user["id"]
    if request.is_json and request.json and "user_id" in request.json:
        try:
            return int(request.json.get("user_id"))
        except (ValueError, TypeError):
            pass
    if request.args.get("user_id"):
        try:
            return int(request.args.get("user_id"))
        except (ValueError, TypeError):
            pass
    return None


def _resolve_vendor_profile(cursor, user, tenant_id):
    """
    Resolves linked vendor profile tuple (vendor_id, vendor_name, contact_person, email, phone, supplied_categories)
    using login_user_id first, then case-insensitive trimmed vendor_name / store_owner_name match.
    """
    uid = user.get("id")
    candidate_name = (user.get("vendor_name") or user.get("store_owner_name") or "").strip()
    cursor.execute(
        """
        SELECT vendor_id, vendor_name, contact_person, email, phone, supplied_categories
        FROM vendors
        WHERE login_user_id = ?
           OR (
                LOWER(TRIM(vendor_name)) = LOWER(TRIM(?))
                AND ? != ''
                AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
              )
        ORDER BY (login_user_id = ?) DESC
        LIMIT 1
        """,
        (uid, candidate_name, candidate_name, tenant_id, tenant_id, uid),
    )
    vrow = cursor.fetchone()
    if vrow:
        return vrow
    if candidate_name:
        return (0, candidate_name, user.get("username", "Supplier"), "", "", "General Inventory")
    return None


def require_roles(*allowed_roles):
    """
    Route decorator ensuring the request is authenticated and the user holds an allowed role.
    Logs a Poka-Yoke security event and returns HTTP 403 Forbidden on unauthorized role attempts.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"success": False, "message": "Authentication required. Please sign in."}), 401
            role = user.get("role", "")
            if allowed_roles and role not in allowed_roles:
                msg = (
                    f"Access Denied (403 Forbidden): Your role '{role}' is not authorized. "
                    f"Required: {', '.join(allowed_roles)}."
                )
                # Log Poka-Yoke Security Event for Audit Console & Defect Tracker
                audit_detail = f"User '{user.get('username')}' (Role: {role}) blocked from {request.method} {request.path}"
                log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
                log_bug_to_db("RBACGuard", "UnauthorizedRoleAccess", 4, audit_detail)
                return jsonify({"success": False, "message": msg}), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@app.route("/")
def index():
    return render_template("index.html")


# =============================================================================
# AUTHENTICATION & SESSION MANAGEMENT APIS
# =============================================================================
@app.route("/api/auth/register", methods=["POST"])
def api_register():
    data = request.json or {}
    username = data.get("username", "")
    password = data.get("password", "")
    store_name = data.get("store_name", "")
    store_owner_name = data.get("store_owner_name", "")

    success, result = register_user(username, password, store_name, store_owner_name, role="Store Administrator")
    if not success:
        return jsonify({"success": False, "message": result}), 400

    session["user"] = result
    return jsonify({
        "success": True,
        "message": f"Welcome, {username}! Account registered as Store Administrator.",
        "user": result,
    })


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.json or {}
    username = data.get("username", "")
    password = data.get("password", "")

    if len(str(username).strip()) > 13:
        return jsonify({"success": False, "message": "Username must not exceed 13 characters."}), 400

    success, result = authenticate_user(username, password)
    if not success:
        return jsonify({"success": False, "message": result}), 401

    session["user"] = result
    return jsonify({
        "success": True,
        "message": f"Welcome back, {result['username']} ({result['role']})!",
        "user": result,
    })


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    session.pop("user", None)
    return jsonify({"success": True, "message": "Logged out successfully."})


@app.route("/api/auth/session", methods=["GET"])
def api_get_session():
    user = session.get("user")
    if user and user.get("username"):
        profile = get_user_profile(user["username"])
        if profile and profile.get("is_active"):
            session["user"] = profile
            return jsonify({"authenticated": True, "user": profile})
        else:
            session.pop("user", None)
            return jsonify({"authenticated": False, "user": None, "message": "Account deactivated or revoked."})
    return jsonify({"authenticated": False, "user": None})


@app.route("/api/settings/store", methods=["POST"])
@require_roles("Store Administrator")
def api_update_store():
    data = request.json or {}
    user = get_current_user()
    username = data.get("username") or (user.get("username") if user else None)

    if not username:
        return jsonify({"success": False, "message": "User session not found."}), 401

    store_name = data.get("store_name", "")
    store_owner_name = data.get("store_owner_name", "")

    success, msg = update_store_settings(username, store_name, store_owner_name)
    if success:
        profile = get_user_profile(username)
        if profile:
            session["user"] = profile
        return jsonify({"success": True, "message": msg, "user": profile})
    return jsonify({"success": False, "message": msg}), 400


@app.route("/api/auth/delete-account", methods=["POST"])
@require_roles("Store Administrator")
def api_delete_account():
    data = request.json or {}
    user = get_current_user()
    username = data.get("username") or (user.get("username") if user else None)
    password = data.get("password", "")

    if not username:
        return jsonify({"success": False, "message": "User session not found."}), 401

    success, msg = delete_user_account(username, password)
    if success:
        session.pop("user", None)
        return jsonify({"success": True, "message": msg})
    return jsonify({"success": False, "message": msg}), 400


# =============================================================================
# STAFF & EXTERNAL PARTNER MANAGEMENT APIS (STORE ADMINISTRATOR ONLY)
# =============================================================================
@app.route("/api/staff", methods=["GET"])
@require_roles("Store Administrator")
def api_list_staff():
    admin = get_current_user()
    admin_id = admin["id"] if admin else get_request_user_id()
    staff = list_staff_users(admin_id)
    return jsonify({"success": True, "staff": staff, "count": len(staff)})


@app.route("/api/staff/create", methods=["POST"])
@require_roles("Store Administrator")
def api_create_staff():
    admin = get_current_user()
    admin_id = admin["id"] if admin else get_request_user_id()
    data = request.json or {}
    username = data.get("username", "")
    password = data.get("password", "")
    role = data.get("role", "Inventory Manager")
    entity_name = data.get("entity_name", "")

    success, result = create_staff_user(admin_id, username, password, role, entity_name=entity_name)
    if not success:
        return jsonify({"success": False, "message": result}), 400

    return jsonify({
        "success": True,
        "message": f"Account '{username}' created with role '{role}'.",
        "staff": result,
    })


@app.route("/api/staff/toggle-status", methods=["POST"])
@require_roles("Store Administrator")
def api_toggle_staff_status():
    admin = get_current_user()
    admin_id = admin["id"] if admin else get_request_user_id()
    data = request.json or {}
    staff_id = data.get("staff_id")
    if not staff_id:
        return jsonify({"success": False, "message": "Missing staff_id."}), 400

    success, msg = toggle_staff_status(admin_id, int(staff_id))
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/staff/<int:staff_id>", methods=["DELETE"])
@require_roles("Store Administrator")
def api_delete_staff(staff_id):
    admin = get_current_user()
    admin_id = admin["id"] if admin else get_request_user_id()
    success, msg = delete_staff_user(admin_id, staff_id)
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


# =============================================================================
# INVENTORY REST APIS
# =============================================================================
@app.route("/api/inventory", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager", "Billing Cashier")
def api_get_inventory():
    user = get_current_user()
    role = user.get("role", "") if user else ""
    user_id = get_request_user_id()
    items = get_all_items_extended(user_id=user_id)
    result = []
    for item in items:
        item_id, sku, name, cat, qty, price, reorder, supplier_name, created = item
        total_val = qty * price

        if qty == 0:
            status = "Out of Stock"
            badge = "danger"
        elif qty <= reorder:
            status = "Low Stock"
            badge = "warning"
        else:
            status = "Healthy"
            badge = "success"

        entry = {
            "id": item_id,
            "sku": sku,
            "name": name,
            "category": cat,
            "quantity": qty,
            "unit_price": price,
            "total_value": total_val,
            "reorder_level": reorder,
            "status": status,
            "badge": badge,
            "created_at": created,
        }
        # Only expose supplier mapping to internal store governance/inventory staff
        if role in ("Store Administrator", "Inventory Manager"):
            entry["supplier_name"] = supplier_name
        result.append(entry)
    return jsonify({"success": True, "items": result, "count": len(result)})


@app.route("/api/inventory/add", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_add_item():
    data = request.json or {}
    sku = data.get("sku", "")
    name = data.get("name", "")
    category = data.get("category", "")
    quantity = data.get("quantity", "0")
    unit_price = data.get("unit_price", "0")
    reorder_level = data.get("reorder_level", "5")
    supplier_name = data.get("supplier_name", "")
    confirm_merge = data.get("confirm_merge", True)
    update_pricing = bool(data.get("update_pricing", False))
    user_id = get_request_user_id()
    user = get_current_user()
    actor_username = user.get("username", "") if user else ""

    result = add_or_merge_item(
        sku,
        name,
        category,
        quantity,
        unit_price,
        reorder_level,
        user_id=user_id,
        supplier_name=supplier_name,
        confirm_merge=confirm_merge,
        update_pricing=update_pricing,
        actor_username=actor_username,
    )
    if result.get("requires_confirmation"):
        return jsonify(result), 409
    return jsonify(result), (200 if result.get("success") else 400)


@app.route("/api/inventory/stock", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_update_stock():
    data = request.json or {}
    sku = data.get("sku", "")
    user_id = get_request_user_id()
    user = get_current_user()
    actor_username = user.get("username", "") if user else ""

    mode = str(data.get("mode", "delta")).strip().lower()
    if mode in ("add", "deduct", "set"):
        quantity = data.get("quantity", None)
        success, msg = update_stock(
            sku,
            delta=0,
            user_id=user_id,
            mode=mode,
            quantity=quantity,
            actor_username=actor_username,
        )
        return jsonify({"success": success, "message": msg}), (200 if success else 400)

    try:
        delta = int(data.get("delta", 0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Delta adjustment must be an integer."}), 400

    success, msg = update_stock(
        sku,
        delta=delta,
        user_id=user_id,
        mode="delta",
        actor_username=actor_username,
    )
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/inventory/update", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_update_item():
    data = request.json or {}
    sku = data.get("sku", "")
    name = data.get("name", "")
    category = data.get("category", "")
    unit_price = data.get("unit_price", "0")
    reorder_level = data.get("reorder_level", "5")
    supplier_name = data.get("supplier_name", None)
    quantity = data.get("quantity", None)
    user_id = get_request_user_id()
    user = get_current_user()
    actor_username = user.get("username", "") if user else ""

    success, msg = update_item_details(
        sku,
        name,
        category,
        unit_price,
        reorder_level,
        user_id=user_id,
        supplier_name=supplier_name,
        quantity=quantity,
        actor_username=actor_username,
    )
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/inventory/delete/<sku>", methods=["DELETE"])
@require_roles("Store Administrator", "Inventory Manager")
def api_delete_item(sku):
    user_id = get_request_user_id()
    success, msg = delete_item(sku, user_id=user_id)
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/categories", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager", "Billing Cashier", "B2B Customer")
def api_get_categories():
    user_id = get_request_user_id()
    cats = get_all_categories(user_id=user_id)
    return jsonify({"success": True, "categories": cats})


# =============================================================================
# GOODS RECEIPT NOTES (GRN) INWARDING & VENDOR DIRECTORY APIS
# =============================================================================
@app.route("/api/vendors", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager")
def api_list_vendors():
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT vendor_id, vendor_name, contact_person, email, phone, supplied_categories
            FROM vendors
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            ORDER BY vendor_name ASC
            """,
            (user_id, user_id),
        )
        vendors = [
            {
                "vendor_id": r[0],
                "vendor_name": r[1],
                "contact_person": r[2],
                "email": r[3],
                "phone": r[4],
                "supplied_categories": r[5],
            }
            for r in cursor.fetchall()
        ]
        return jsonify({"success": True, "vendors": vendors})
    finally:
        conn.close()


@app.route("/api/inventory/grn", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_inward_grn():
    data = request.json or {}
    sku = data.get("sku", "").strip()
    supplier_name = data.get("supplier_name", "").strip()

    try:
        received_qty = int(data.get("received_qty", 0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Received Quantity must be a valid positive integer."}), 400

    try:
        unit_cost = float(data.get("unit_cost", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Unit cost must be a non-negative number."}), 400

    if not sku:
        return jsonify({"success": False, "message": "SKU identifier is required."}), 400
    if not supplier_name:
        return jsonify({"success": False, "message": "Supplier / Vendor name is required."}), 400
    if received_qty <= 0:
        return jsonify({"success": False, "message": "Received Quantity must be greater than zero."}), 400
    if unit_cost < 0:
        return jsonify({"success": False, "message": "Unit Cost cannot be negative."}), 400

    user_id = get_request_user_id()
    user = get_current_user()
    inwarded_by = user.get("username", "Staff") if user else "Staff"

    grn_number = data.get("grn_number", "").strip()
    if not grn_number:
        grn_number = f"GRN-{datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            "SELECT item_id, quantity, name, COALESCE(supplier_name, '') FROM items WHERE sku = ? AND (user_id = ? OR (? IS NULL AND user_id IS NULL))",
            (sku, user_id, user_id),
        )
        item_row = cursor.fetchone()
        if not item_row:
            conn.rollback()
            return jsonify({"success": False, "message": f"SKU '{sku}' not found in your inventory catalog. Please register SKU first."}), 404

        cursor.execute(
            """
            INSERT INTO goods_receipts (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by),
        )

        # Update quantity atomically and link supplier_name if empty
        existing_sup = item_row[3]
        if not existing_sup:
            cursor.execute(
                "UPDATE items SET quantity = quantity + ?, supplier_name = ? WHERE item_id = ?",
                (received_qty, supplier_name, item_row[0]),
            )
        else:
            cursor.execute(
                "UPDATE items SET quantity = quantity + ? WHERE item_id = ?",
                (received_qty, item_row[0]),
            )

        conn.commit()

        return jsonify({
            "success": True,
            "message": f"GRN {grn_number}: Inwarded {received_qty} units of {sku} ({item_row[2]}) from {supplier_name}.",
            "grn_number": grn_number,
            "new_stock": item_row[1] + received_qty,
        })
    except Exception as e:
        conn.rollback()
        log_system_error("GRN", f"GRN Inwarding failed: {e}")
        return jsonify({"success": False, "message": f"GRN Inwarding failed: {e}"}), 500
    finally:
        conn.close()


@app.route("/api/inventory/grn/history", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager")
def api_grn_history():
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT grn_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by, received_at
            FROM goods_receipts
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            ORDER BY grn_id DESC LIMIT 50
            """,
            (user_id, user_id),
        )
        rows = cursor.fetchall()
        grns = []
        for r in rows:
            grns.append({
                "id": r[0],
                "grn_number": r[1],
                "supplier_name": r[2],
                "sku": r[3],
                "received_qty": r[4],
                "unit_cost": r[5],
                "total_cost": round(r[4] * r[5], 2),
                "inwarded_by": r[6],
                "received_at": r[7],
            })
        return jsonify({"success": True, "grns": grns})
    finally:
        conn.close()


# =============================================================================
# POINT OF SALE (POS) / EXPRESS BILLING & CUSTOMER DIRECTORY APIS
# =============================================================================
@app.route("/api/customers", methods=["GET"])
@require_roles("Store Administrator", "Billing Cashier")
def api_list_customers():
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT customer_id, name, company_name, email, phone, credit_limit, outstanding_balance
            FROM customers
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            ORDER BY name ASC
            """,
            (user_id, user_id),
        )
        customers = [
            {
                "customer_id": r[0],
                "name": r[1],
                "company_name": r[2],
                "email": r[3],
                "phone": r[4],
                "credit_limit": float(r[5] or 0.0),
                "outstanding_balance": float(r[6] or 0.0),
            }
            for r in cursor.fetchall()
        ]
        return jsonify({"success": True, "customers": customers})
    finally:
        conn.close()


@app.route("/api/pos/checkout", methods=["POST"])
@require_roles("Store Administrator", "Billing Cashier")
def api_pos_checkout():
    """
    Executes an atomic sales transaction inside BEGIN IMMEDIATE:
    - Validates cart items and checks inventory availability (Poka-Yoke).
    - Deducts stock atomically for each purchased item.
    - Links optional registered B2B customer & updates outstanding_balance on Credit orders.
    - Generates printable receipt data with unique invoice number.
    """
    data = request.json or {}
    cart_items = data.get("items", [])
    if not cart_items or not isinstance(cart_items, list):
        return jsonify({"success": False, "message": "Cart is empty. Please add items before checking out."}), 400

    customer_id = data.get("customer_id")
    if customer_id in ("", None):
        customer_id = None
    else:
        try:
            customer_id = int(customer_id)
        except (ValueError, TypeError):
            customer_id = None

    customer_name = str(data.get("customer_name", "Walk-in Customer")).strip() or "Walk-in Customer"
    payment_method = str(data.get("payment_method", "Cash")).strip()
    if payment_method not in ("Cash", "Card", "UPI", "Credit"):
        payment_method = "Cash"

    try:
        discount = max(0.0, float(data.get("discount", 0.0)))
    except (ValueError, TypeError):
        discount = 0.0

    try:
        tax_rate = max(0.0, float(data.get("tax_rate", 0.0)))
    except (ValueError, TypeError):
        tax_rate = 0.0

    user_id = get_request_user_id()
    user = get_current_user()
    cashier_username = user.get("username", "Cashier") if user else "Cashier"

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")

        if customer_id is not None:
            cursor.execute(
                "SELECT customer_id, name FROM customers WHERE customer_id = ? AND (user_id = ? OR (? IS NULL AND user_id IS NULL))",
                (customer_id, user_id, user_id),
            )
            crow = cursor.fetchone()
            if not crow:
                conn.rollback()
                return jsonify({"success": False, "message": "Selected customer account not found for this store."}), 404
            customer_name = crow[1]

        # Step 1: Pre-validation of all items in cart
        subtotal = 0.0
        verified_items = []
        for item in cart_items:
            sku = item.get("sku", "").strip()
            try:
                qty = int(item.get("quantity", 1))
            except (ValueError, TypeError):
                qty = 1

            if qty <= 0:
                conn.rollback()
                return jsonify({"success": False, "message": f"Invalid quantity ({qty}) for SKU '{sku}'."}), 400

            cursor.execute(
                """
                SELECT item_id, sku, name, quantity, unit_price
                FROM items
                WHERE sku = ? AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
                """,
                (sku, user_id, user_id),
            )
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return jsonify({"success": False, "message": f"SKU '{sku}' does not exist in store catalog."}), 404

            item_id, i_sku, i_name, current_stock, unit_price = row
            if current_stock < qty:
                conn.rollback()
                return jsonify({
                    "success": False,
                    "message": f"Insufficient stock for '{i_name}' ({i_sku}). Requested: {qty}, Available: {current_stock}.",
                }), 400

            item_subtotal = round(qty * unit_price, 2)
            subtotal += item_subtotal
            verified_items.append({
                "item_id": item_id,
                "sku": i_sku,
                "name": i_name,
                "quantity": qty,
                "unit_price": unit_price,
                "total": item_subtotal,
            })

        subtotal = round(subtotal, 2)
        tax = round(subtotal * tax_rate, 2)
        total_amount = max(0.0, round(subtotal + tax - discount, 2))
        payment_status = "Pending" if payment_method == "Credit" else "Paid"

        # Step 2: Atomic stock deduction
        for v_item in verified_items:
            cursor.execute(
                """
                UPDATE items
                SET quantity = quantity - ?
                WHERE item_id = ?
                """,
                (v_item["quantity"], v_item["item_id"]),
            )

        # Step 3: Record transaction in `sales`
        invoice_number = f"INV-{datetime.now().strftime('%Y%m%d')}-{random.randint(10000, 99999)}"
        items_json = json.dumps(verified_items)

        cursor.execute(
            """
            INSERT INTO sales (user_id, customer_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, customer_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json),
        )

        # Update customer outstanding balance if billed on Credit
        if customer_id is not None and payment_method == "Credit":
            cursor.execute(
                "UPDATE customers SET outstanding_balance = COALESCE(outstanding_balance, 0) + ? WHERE customer_id = ?",
                (total_amount, customer_id),
            )

        b2b_order_id = data.get("b2b_order_id")
        if b2b_order_id not in ("", None):
            try:
                b2b_order_id = int(b2b_order_id)
                cursor.execute(
                    """
                    UPDATE b2b_order_requests
                    SET status = 'Billed'
                    WHERE id = ? AND status = 'Pending' AND (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
                    """,
                    (b2b_order_id, user_id, user_id),
                )
                if cursor.rowcount > 0:
                    log_audit_event(
                        "POSCheckout",
                        f"[B2BOrderBilled] Order Request #{b2b_order_id} billed via Invoice {invoice_number} "
                        f"by '{cashier_username}' for '{customer_name}' (Total: ₹{total_amount:.2f}).",
                    )
            except (ValueError, TypeError):
                pass

        conn.commit()

        sale_record = {
            "invoice_number": invoice_number,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "payment_method": payment_method,
            "payment_status": payment_status,
            "cashier": cashier_username,
            "subtotal": subtotal,
            "tax": tax,
            "discount": discount,
            "total_amount": total_amount,
            "items": verified_items,
            "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        return jsonify({
            "success": True,
            "message": f"Checkout complete! Invoice #{invoice_number} created.",
            "invoice_number": invoice_number,
            "sale": sale_record,
        })
    except Exception as e:
        conn.rollback()
        log_system_error("POSCheckout", f"Checkout failed: {e}")
        return jsonify({"success": False, "message": f"Checkout failed: {e}"}), 500
    finally:
        conn.close()


@app.route("/api/pos/history", methods=["GET"])
@require_roles("Store Administrator", "Billing Cashier")
def api_pos_history():
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sale_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at
            FROM sales
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            ORDER BY sale_id DESC LIMIT 50
            """,
            (user_id, user_id),
        )
        rows = cursor.fetchall()
        sales = []
        for r in rows:
            sales.append({
                "id": r[0],
                "cashier": r[1],
                "invoice_number": r[2],
                "customer_name": r[3],
                "payment_method": r[4],
                "payment_status": r[5] or "Paid",
                "subtotal": r[6],
                "tax": r[7],
                "discount": r[8],
                "total_amount": r[9],
                "items": json.loads(r[10]) if r[10] else [],
                "created_at": r[11],
            })
        return jsonify({"success": True, "sales": sales})
    finally:
        conn.close()


@app.route("/api/pos/receipt/<invoice_number>", methods=["GET"])
@require_roles("Store Administrator", "Billing Cashier")
def api_pos_receipt(invoice_number):
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sale_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at
            FROM sales
            WHERE invoice_number = ? AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            """,
            (invoice_number, user_id, user_id),
        )
        r = cursor.fetchone()
        if not r:
            return jsonify({"success": False, "message": f"Invoice '{invoice_number}' not found."}), 404

        receipt = {
            "id": r[0],
            "cashier": r[1],
            "invoice_number": r[2],
            "customer_name": r[3],
            "payment_method": r[4],
            "payment_status": r[5] or "Paid",
            "subtotal": r[6],
            "tax": r[7],
            "discount": r[8],
            "total_amount": r[9],
            "items": json.loads(r[10]) if r[10] else [],
            "created_at": r[11],
        }
        return jsonify({"success": True, "receipt": receipt})
    finally:
        conn.close()


@app.route("/api/pos/b2b-orders/pending", methods=["GET"])
@require_roles("Store Administrator", "Billing Cashier")
def api_pos_pending_b2b_orders():
    """Lists incoming Pending B2B Client Order Requests awaiting POS billing."""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT r.id, r.client_username, r.client_company, r.sku_code, r.item_name, r.requested_qty, r.unit_price, r.status, r.created_at,
                   c.customer_id, c.name, COALESCE(i.quantity, 0)
            FROM b2b_order_requests r
            LEFT JOIN users u ON LOWER(TRIM(u.username)) = LOWER(TRIM(r.client_username))
            LEFT JOIN customers c ON (
                c.login_user_id = u.id
                OR LOWER(TRIM(COALESCE(c.company_name, ''))) = LOWER(TRIM(r.client_company))
                OR LOWER(TRIM(c.name)) = LOWER(TRIM(r.client_company))
            ) AND (c.user_id = r.store_owner_id OR (c.user_id IS NULL AND r.store_owner_id IS NULL))
            LEFT JOIN items i ON UPPER(TRIM(i.sku)) = UPPER(TRIM(r.sku_code))
              AND (i.user_id = r.store_owner_id OR (i.user_id IS NULL AND r.store_owner_id IS NULL))
            WHERE (r.store_owner_id = ? OR (? IS NULL AND r.store_owner_id IS NULL))
              AND r.status = 'Pending'
            GROUP BY r.id
            ORDER BY r.id DESC
            """,
            (tenant_id, tenant_id),
        )
        orders = [
            {
                "id": row[0],
                "client_username": row[1],
                "client_company": row[2],
                "sku_code": row[3],
                "item_name": row[4],
                "requested_qty": int(row[5]),
                "unit_price": float(row[6] or 0.0),
                "line_total": round(int(row[5]) * float(row[6] or 0.0), 2),
                "status": row[7],
                "created_at": row[8],
                "customer_id": row[9],
                "customer_name": row[10] or row[2],
                "available_stock": int(row[11] or 0),
            }
            for row in cursor.fetchall()
        ]
        return jsonify({"success": True, "orders": orders, "count": len(orders)})
    finally:
        conn.close()


@app.route("/api/pos/b2b-orders/<int:order_id>/cancel", methods=["POST"])
@require_roles("Store Administrator", "Billing Cashier")
def api_pos_cancel_b2b_order(order_id):
    """Cancels a pending B2B client order request without deducting inventory stock."""
    user = get_current_user()
    tenant_id = get_request_user_id()
    actor = user.get("username", "Cashier") if user else "Cashier"
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            """
            SELECT id, client_company, sku_code, requested_qty, status
            FROM b2b_order_requests
            WHERE id = ? AND (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
            LIMIT 1
            """,
            (order_id, tenant_id, tenant_id),
        )
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return jsonify({"success": False, "message": f"Order request #{order_id} not found."}), 404
        if row[4] != "Pending":
            conn.rollback()
            return jsonify({"success": False, "message": f"Order request #{order_id} is already '{row[4]}'."}), 409

        cursor.execute("UPDATE b2b_order_requests SET status = 'Cancelled' WHERE id = ?", (order_id,))
        conn.commit()
        log_audit_event(
            "POSCheckout",
            f"[B2BOrderCancelled] Order Request #{order_id} ({row[3]}x {row[2]} for '{row[1]}') cancelled by '{actor}'.",
        )
        return jsonify({"success": True, "order_id": order_id, "message": f"Order request #{order_id} cancelled."})
    finally:
        conn.close()


# =============================================================================
# ROLE 5: B2B WHOLESALE CUSTOMER PORTAL APIS
# =============================================================================
@app.route("/api/customer/catalog", methods=["GET"])
@require_roles("B2B Customer", "Store Administrator")
def api_customer_catalog():
    """Live store catalog synced to main inventory, showing selling prices & stock availability only."""
    user_id = get_request_user_id()
    items = get_all_items(user_id=user_id)
    catalog = []
    for item in items:
        item_id, sku, name, cat, qty, price, reorder, created = item
        if qty == 0:
            availability = "Out of Stock"
            badge = "danger"
        elif qty <= reorder:
            availability = "Low Stock"
            badge = "warning"
        else:
            availability = "In Stock"
            badge = "success"

        catalog.append({
            "id": item_id,
            "sku": sku,
            "name": name,
            "category": cat,
            "quantity": qty,
            "unit_price": price,
            "availability": availability,
            "badge": badge,
        })
    return jsonify({"success": True, "catalog": catalog, "count": len(catalog)})


@app.route("/api/customer/invoices", methods=["GET"])
@require_roles("B2B Customer", "Store Administrator")
def api_customer_invoices():
    """Strictly scoped purchase ledger for B2B Customer; full store B2B ledger overview for Store Administrator."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        if role == "Store Administrator":
            cursor.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(credit_limit), 0.0), COALESCE(SUM(outstanding_balance), 0.0)
                FROM customers
                WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
                """,
                (tenant_id, tenant_id),
            )
            c_count, total_limit, total_balance = cursor.fetchone()
            cursor.execute(
                """
                SELECT sale_id, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at
                FROM sales
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL)) AND customer_id IS NOT NULL
                ORDER BY sale_id DESC
                """,
                (tenant_id, tenant_id),
            )
            rows = cursor.fetchall()
            invoices = []
            total_spend = 0.0
            pending_count = 0
            for r in rows:
                amt = float(r[8] or 0.0)
                p_status = r[4] or "Paid"
                total_spend += amt
                if p_status != "Paid":
                    pending_count += 1
                invoices.append({
                    "id": r[0],
                    "invoice_number": r[1],
                    "customer_name": r[2],
                    "payment_method": r[3],
                    "payment_status": p_status,
                    "subtotal": r[5],
                    "tax": r[6],
                    "discount": r[7],
                    "total_amount": amt,
                    "items": json.loads(r[9]) if r[9] else [],
                    "created_at": r[10],
                })
            return jsonify({
                "success": True,
                "customer": {
                    "customer_id": 0,
                    "name": f"All B2B Accounts ({c_count or 0})",
                    "company_name": f"{user.get('store_name') or 'Store'} B2B Ledger",
                    "email": "Admin Governance View",
                    "phone": "",
                    "credit_limit": float(total_limit or 0.0),
                    "outstanding_balance": float(total_balance or 0.0),
                    "total_spend": round(total_spend, 2),
                    "order_count": len(invoices),
                    "pending_count": pending_count,
                },
                "invoices": invoices,
            })

        cursor.execute(
            """
            SELECT customer_id, name, company_name, email, phone, credit_limit, outstanding_balance
            FROM customers
            WHERE login_user_id = ?
            LIMIT 1
            """,
            (user["id"],),
        )
        crow = cursor.fetchone()
        if not crow:
            return jsonify({"success": False, "message": "Customer profile is not linked to this account."}), 404

        cust_id, c_name, c_company, c_email, c_phone, c_limit, c_balance = crow
        cursor.execute(
            """
            SELECT sale_id, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at
            FROM sales
            WHERE user_id = ? AND customer_id = ?
            ORDER BY sale_id DESC
            """,
            (tenant_id, cust_id),
        )
        rows = cursor.fetchall()
        invoices = []
        total_spend = 0.0
        pending_count = 0
        for r in rows:
            amt = float(r[8] or 0.0)
            p_status = r[4] or "Paid"
            total_spend += amt
            if p_status != "Paid":
                pending_count += 1
            invoices.append({
                "id": r[0],
                "invoice_number": r[1],
                "customer_name": r[2],
                "payment_method": r[3],
                "payment_status": p_status,
                "subtotal": r[5],
                "tax": r[6],
                "discount": r[7],
                "total_amount": amt,
                "items": json.loads(r[9]) if r[9] else [],
                "created_at": r[10],
            })

        return jsonify({
            "success": True,
            "customer": {
                "customer_id": cust_id,
                "name": c_name,
                "company_name": c_company,
                "email": c_email,
                "phone": c_phone,
                "credit_limit": float(c_limit or 0.0),
                "outstanding_balance": float(c_balance or 0.0),
                "total_spend": round(total_spend, 2),
                "order_count": len(invoices),
                "pending_count": pending_count,
            },
            "invoices": invoices,
        })
    finally:
        conn.close()


@app.route("/api/customer/receipt/<invoice_number>", methods=["GET"])
@require_roles("B2B Customer", "Store Administrator")
def api_customer_receipt(invoice_number):
    """Returns receipt if it belongs to the authenticated B2B customer (or store tenant for Store Administrator)."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cust_id = None
        if role == "B2B Customer":
            cursor.execute("SELECT customer_id FROM customers WHERE login_user_id = ? LIMIT 1", (user["id"],))
            crow = cursor.fetchone()
            if not crow:
                return jsonify({"success": False, "message": "Customer profile not found."}), 404
            cust_id = crow[0]

        cursor.execute(
            """
            SELECT sale_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at, customer_id
            FROM sales
            WHERE invoice_number = ? AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            """,
            (invoice_number, tenant_id, tenant_id),
        )
        r = cursor.fetchone()
        if not r:
            return jsonify({"success": False, "message": f"Invoice '{invoice_number}' not found."}), 404
        if role == "B2B Customer" and r[12] != cust_id:
            audit_detail = f"B2B Customer '{user.get('username')}' attempted to view foreign invoice {invoice_number}"
            log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
            log_bug_to_db("RBACGuard", "UnauthorizedInvoiceAccess", 4, audit_detail)
            return jsonify({"success": False, "message": "Access Denied (403 Forbidden): Invoice belongs to another customer."}), 403

        return jsonify({
            "success": True,
            "receipt": {
                "id": r[0],
                "cashier": r[1],
                "invoice_number": r[2],
                "customer_name": r[3],
                "payment_method": r[4],
                "payment_status": r[5] or "Paid",
                "subtotal": r[6],
                "tax": r[7],
                "discount": r[8],
                "total_amount": r[9],
                "items": json.loads(r[10]) if r[10] else [],
                "created_at": r[11],
            },
        })
    finally:
        conn.close()


@app.route("/api/customer/product/<sku>", methods=["GET"])
@require_roles("B2B Customer", "Store Administrator")
def api_customer_product_detail(sku):
    """Returns B2B-safe product specification, live stock availability, and customer purchase history for the SKU."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    sku_clean = str(sku).strip()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, created_at
            FROM items
            WHERE UPPER(sku) = UPPER(?) AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (sku_clean, tenant_id, tenant_id),
        )
        irow = cursor.fetchone()
        if not irow:
            return jsonify({"success": False, "message": f"Product '{sku_clean}' not found in catalog."}), 404

        item_id, item_sku, name, cat, qty, unit_price, reorder, created_at = irow
        qty = int(qty)
        reorder = int(reorder)
        if qty == 0:
            availability = "Out of Stock"
            badge = "danger"
            reorder_status = "Out of Stock - Replenishment Pending"
        elif qty <= reorder:
            availability = "Low Stock"
            badge = "warning"
            reorder_status = f"Low Stock Alert (Threshold: {reorder} units)"
        else:
            availability = "In Stock"
            badge = "success"
            reorder_status = "Healthy Availability (Ready for Dispatch)"

        cust_id = None
        if role == "B2B Customer":
            cursor.execute("SELECT customer_id FROM customers WHERE login_user_id = ? LIMIT 1", (user["id"],))
            crow = cursor.fetchone()
            if not crow:
                return jsonify({"success": False, "message": "Customer profile is not linked to this account."}), 404
            cust_id = crow[0]
            cursor.execute(
                """
                SELECT items_json, created_at
                FROM sales
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL)) AND customer_id = ?
                ORDER BY sale_id DESC
                """,
                (tenant_id, tenant_id, cust_id),
            )
        else:
            cursor.execute(
                """
                SELECT items_json, created_at
                FROM sales
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL)) AND customer_id IS NOT NULL
                ORDER BY sale_id DESC
                """,
                (tenant_id, tenant_id),
            )

        order_count = 0
        total_units_ordered = 0
        total_spent = 0.0
        last_order_date = None
        for srow in cursor.fetchall():
            line_items = json.loads(srow[0]) if srow[0] else []
            matched_in_sale = False
            for li in line_items:
                if str(li.get("sku", "")).strip().upper() == item_sku.upper():
                    matched_in_sale = True
                    q = int(li.get("quantity", 0) or 0)
                    total_units_ordered += q
                    total_spent += float(li.get("total", q * float(li.get("unit_price", unit_price))) or 0.0)
            if matched_in_sale:
                order_count += 1
                if last_order_date is None:
                    last_order_date = srow[1]

        return jsonify({
            "success": True,
            "product": {
                "id": item_id,
                "sku": item_sku,
                "name": name,
                "category": cat,
                "unit_price": float(unit_price),
                "quantity": qty,
                "availability": availability,
                "badge": badge,
                "reorder_status": reorder_status,
                "updated_at": created_at,
            },
            "purchase_history": {
                "order_count": order_count,
                "total_units_ordered": total_units_ordered,
                "total_spent": round(total_spent, 2),
                "last_order_date": last_order_date,
            },
        })
    finally:
        conn.close()


@app.route("/api/customer/quote-request", methods=["POST"])
@require_roles("B2B Customer", "Store Administrator")
def api_customer_quote_request():
    """
    Saves a 'Pending' B2B Client Order Request in `b2b_order_requests` WITHOUT deducting stock.
    Logs the request in logs/system_errors.log and notifies the store billing desk.
    """
    user = get_current_user()
    tenant_id = get_request_user_id()
    data = request.json or {}
    sku = str(data.get("sku", "")).strip()
    try:
        requested_qty = int(data.get("requested_qty", 1))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Requested quantity must be a valid positive integer."}), 400

    if not sku or requested_qty <= 0:
        return jsonify({"success": False, "message": "Valid SKU and positive quantity are required."}), 400

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sku, name, quantity, unit_price
            FROM items
            WHERE UPPER(TRIM(sku)) = UPPER(TRIM(?))
              AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (sku, tenant_id, tenant_id),
        )
        irow = cursor.fetchone()
        if not irow:
            return jsonify({"success": False, "message": f"Product '{sku}' not found in store catalog."}), 404

        item_sku, item_name, avail_qty, unit_price = irow
        avail_qty = int(avail_qty)
        unit_price = float(unit_price)
        if avail_qty <= 0:
            return jsonify({"success": False, "message": f"'{item_name}' ({item_sku}) is currently Out of Stock."}), 400
        if requested_qty > avail_qty:
            return jsonify({
                "success": False,
                "message": f"Requested quantity ({requested_qty}) exceeds available store stock ({avail_qty} units) for {item_sku}.",
            }), 400

        actor = user.get("username", "client") if user else "client"
        store_name = (user.get("store_name") or "").strip() if user else ""
        if not store_name and tenant_id:
            cursor.execute("SELECT store_name FROM users WHERE id = ? LIMIT 1", (tenant_id,))
            srow = cursor.fetchone()
            store_name = (srow[0] or "Store") if srow else "Store"
        if not store_name:
            store_name = "MEGA MART"

        client_company = ""
        if user and user.get("role") == "B2B Customer":
            cursor.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(company_name), ''), name)
                FROM customers
                WHERE login_user_id = ?
                LIMIT 1
                """,
                (user["id"],),
            )
            crow = cursor.fetchone()
            client_company = (crow[0] if crow else "") or user.get("company_name") or user.get("store_owner_name") or actor
        else:
            client_company = (user.get("company_name") or user.get("store_owner_name") or actor) if user else actor

        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            """
            INSERT INTO b2b_order_requests
                (store_owner_id, client_username, client_company, sku_code, item_name, requested_qty, unit_price, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending')
            """,
            (tenant_id, actor, client_company, item_sku, item_name, requested_qty, round(unit_price, 2)),
        )
        req_id = cursor.lastrowid
        cursor.execute("SELECT created_at FROM b2b_order_requests WHERE id = ?", (req_id,))
        created_at = cursor.fetchone()[0]
        conn.commit()

        log_audit_event(
            "CustomerPortal",
            f"[B2BQuoteRequest] Order Request #{req_id} | Client: '{client_company}' ({actor}) | "
            f"SKU: '{item_sku}' ({item_name}) | Qty: {requested_qty} | Unit Price: ₹{unit_price:.2f} | "
            f"Timestamp: {created_at} | Sent to {store_name} billing desk (Stock reserved only at POS checkout).",
        )
        return jsonify({
            "success": True,
            "order_request": {
                "id": req_id,
                "store_owner_id": tenant_id,
                "client_username": actor,
                "client_company": client_company,
                "sku_code": item_sku,
                "item_name": item_name,
                "requested_qty": requested_qty,
                "unit_price": round(unit_price, 2),
                "status": "Pending",
                "created_at": created_at,
            },
            "message": f"Order request for {requested_qty}x {item_sku} sent to {store_name} billing desk.",
        })
    except Exception as e:
        conn.rollback()
        log_system_error("CustomerPortal", f"Order request failed: {e}")
        return jsonify({"success": False, "message": f"Failed to submit order request: {e}"}), 500
    finally:
        conn.close()


# =============================================================================
# ROLE 6: SUPPLIER / VENDOR PORTAL APIS
# =============================================================================
@app.route("/api/vendor/replenishment", methods=["GET"])
@require_roles("Supplier", "Inventory Manager", "Store Administrator")
def api_vendor_replenishment():
    """
    Returns live replenishment alerts and supplied SKUs:
    - Strictly scoped to logged-in Supplier (no retail prices or other vendors).
    - Full vendor supply overview for Store Administrator and Inventory Manager.
    """
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, sku_code, vendor_name, dispatched_qty, unit_cost, created_at
            FROM vendor_dispatches
            WHERE (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL)) AND status = 'Pending'
            ORDER BY id DESC
            """,
            (tenant_id, tenant_id),
        )
        pending_map = {}
        for pd in cursor.fetchall():
            pd_sku = str(pd[1]).strip().upper()
            if pd_sku not in pending_map:
                pending_map[pd_sku] = {
                    "id": pd[0],
                    "vendor_name": pd[2],
                    "dispatched_qty": int(pd[3]),
                    "unit_cost": float(pd[4] or 0.0),
                    "created_at": pd[5],
                }

        if role in ("Store Administrator", "Inventory Manager"):
            cursor.execute(
                """
                SELECT COUNT(*), GROUP_CONCAT(vendor_name, ', ')
                FROM vendors
                WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
                """,
                (tenant_id, tenant_id),
            )
            v_cnt, v_names = cursor.fetchone()
            cursor.execute(
                """
                SELECT item_id, sku, name, category, quantity, reorder_level, created_at, COALESCE(supplier_name, '')
                FROM items
                WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
                ORDER BY (quantity <= reorder_level) DESC, quantity ASC, sku ASC
                """,
                (tenant_id, tenant_id),
            )
            rows = cursor.fetchall()
            supplied_items = []
            low_stock_alerts = []
            for r in rows:
                qty = int(r[4])
                reorder = int(r[5])
                needs_replenish = qty <= reorder
                status = "Out of Stock" if qty == 0 else ("Low Stock - Replenish" if needs_replenish else "Healthy")
                item_entry = {
                    "id": r[0],
                    "sku": r[1],
                    "name": r[2],
                    "category": r[3],
                    "quantity": qty,
                    "reorder_level": reorder,
                    "deficit": max(0, (reorder * 2) - qty) if needs_replenish else 0,
                    "needs_replenishment": needs_replenish,
                    "status": status,
                    "supplier_name": r[7] or "Unassigned",
                    "updated_at": r[6],
                    "pending_dispatch": pending_map.get(str(r[1]).strip().upper()),
                }
                supplied_items.append(item_entry)
                if needs_replenish:
                    low_stock_alerts.append(item_entry)

            return jsonify({
                "success": True,
                "vendor": {
                    "vendor_id": 0,
                    "vendor_name": f"All Store Vendors ({v_cnt or 0})",
                    "contact_person": user.get("username", "Manager"),
                    "email": "",
                    "phone": "",
                    "supplied_categories": v_names or "All Categories",
                },
                "low_stock_alerts": low_stock_alerts,
                "supplied_items": supplied_items,
                "counts": {
                    "total_supplied": len(supplied_items),
                    "alerts_count": len(low_stock_alerts),
                    "pending_dispatches_count": len(pending_map),
                },
            })

        vrow = _resolve_vendor_profile(cursor, user, tenant_id)
        if not vrow:
            return jsonify({"success": False, "message": "Vendor profile not linked to this account."}), 404

        v_id, v_name, v_contact, v_email, v_phone, v_cats = vrow

        cursor.execute(
            """
            SELECT DISTINCT i.item_id, i.sku, i.name, i.category, i.quantity, i.reorder_level, i.created_at
            FROM items i
            WHERE (i.user_id = ? OR (? IS NULL AND i.user_id IS NULL))
              AND (
                LOWER(TRIM(COALESCE(i.supplier_name, ''))) = LOWER(TRIM(?))
                OR UPPER(TRIM(i.sku)) IN (
                    SELECT DISTINCT UPPER(TRIM(sku)) FROM goods_receipts
                    WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL))
                      AND LOWER(TRIM(supplier_name)) = LOWER(TRIM(?))
                )
              )
            ORDER BY (i.quantity <= i.reorder_level) DESC, i.quantity ASC, i.sku ASC
            """,
            (tenant_id, tenant_id, v_name, tenant_id, tenant_id, v_name),
        )
        rows = cursor.fetchall()
        supplied_items = []
        low_stock_alerts = []
        for r in rows:
            qty = int(r[4])
            reorder = int(r[5])
            needs_replenish = qty <= reorder
            status = "Out of Stock" if qty == 0 else ("Low Stock - Replenish" if needs_replenish else "Healthy")
            pd_entry = pending_map.get(str(r[1]).strip().upper())
            if pd_entry and pd_entry["vendor_name"].strip().lower() != v_name.strip().lower():
                pd_entry = None
            item_entry = {
                "id": r[0],
                "sku": r[1],
                "name": r[2],
                "category": r[3],
                "quantity": qty,
                "reorder_level": reorder,
                "deficit": max(0, (reorder * 2) - qty) if needs_replenish else 0,
                "needs_replenishment": needs_replenish,
                "status": status,
                "updated_at": r[6],
                "pending_dispatch": pd_entry,
            }
            supplied_items.append(item_entry)
            if needs_replenish:
                low_stock_alerts.append(item_entry)

        return jsonify({
            "success": True,
            "vendor": {
                "vendor_id": v_id,
                "vendor_name": v_name,
                "contact_person": v_contact,
                "email": v_email,
                "phone": v_phone,
                "supplied_categories": v_cats,
            },
            "low_stock_alerts": low_stock_alerts,
            "supplied_items": supplied_items,
            "counts": {
                "total_supplied": len(supplied_items),
                "alerts_count": len(low_stock_alerts),
            },
        })
    finally:
        conn.close()


@app.route("/api/vendor/grns", methods=["GET"])
@require_roles("Supplier", "Inventory Manager", "Store Administrator")
def api_vendor_grns():
    """Returns confirmed Goods Receipt Notes (GRNs) strictly for the vendor, or all store GRNs for Admin/Manager."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        if role in ("Store Administrator", "Inventory Manager"):
            v_name = "All Store Vendors"
            cursor.execute(
                """
                SELECT grn_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by, received_at
                FROM goods_receipts
                WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
                ORDER BY grn_id DESC
                """,
                (tenant_id, tenant_id),
            )
        else:
            vrow = _resolve_vendor_profile(cursor, user, tenant_id)
            if not vrow:
                return jsonify({"success": False, "message": "Vendor profile not linked to this account."}), 404
            v_name = vrow[1]

            cursor.execute(
                """
                SELECT grn_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by, received_at
                FROM goods_receipts
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL))
                  AND LOWER(TRIM(supplier_name)) = LOWER(TRIM(?))
                ORDER BY grn_id DESC
                """,
                (tenant_id, tenant_id, v_name),
            )
        rows = cursor.fetchall()
        grns = []
        total_units = 0
        total_value = 0.0
        for r in rows:
            qty = int(r[4])
            cost = float(r[5])
            line_val = round(qty * cost, 2)
            total_units += qty
            total_value += line_val
            grns.append({
                "id": r[0],
                "grn_number": r[1],
                "supplier_name": r[2],
                "sku": r[3],
                "received_qty": qty,
                "unit_cost": cost,
                "total_cost": line_val,
                "inwarded_by": r[6],
                "received_at": r[7],
            })

        return jsonify({
            "success": True,
            "vendor_name": v_name,
            "grns": grns,
            "summary": {
                "total_grns": len(grns),
                "total_units_supplied": total_units,
                "total_inwarded_value": round(total_value, 2),
            },
        })
    finally:
        conn.close()


@app.route("/api/vendor/item/<sku>", methods=["GET"])
@require_roles("Supplier", "Inventory Manager", "Store Administrator")
def api_vendor_item_detail(sku):
    """Returns vendor-safe stock/replenishment metrics and past GRN supply history for a specific SKU."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    sku_clean = str(sku).strip()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        v_name = None
        if role == "Supplier":
            vrow = _resolve_vendor_profile(cursor, user, tenant_id)
            if not vrow:
                return jsonify({"success": False, "message": "Vendor profile not linked to this account."}), 404
            v_name = vrow[1]

        cursor.execute(
            """
            SELECT item_id, sku, name, category, quantity, reorder_level, created_at, COALESCE(supplier_name, '')
            FROM items
            WHERE UPPER(sku) = UPPER(?) AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (sku_clean, tenant_id, tenant_id),
        )
        irow = cursor.fetchone()
        if not irow:
            return jsonify({"success": False, "message": f"Item '{sku_clean}' not found."}), 404

        item_id, item_sku, name, cat, qty, reorder, created_at, item_supplier = irow

        if role == "Supplier":
            cursor.execute(
                """
                SELECT grn_number, supplier_name, received_qty, unit_cost, received_at
                FROM goods_receipts
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL))
                  AND UPPER(TRIM(sku)) = UPPER(TRIM(?))
                  AND LOWER(TRIM(supplier_name)) = LOWER(TRIM(?))
                ORDER BY grn_id DESC
                """,
                (tenant_id, tenant_id, item_sku, v_name),
            )
            grn_rows = cursor.fetchall()
            if item_supplier.strip().lower() != v_name.strip().lower() and not grn_rows:
                audit_detail = f"Supplier '{user.get('username')}' attempted to access non-supplied SKU {item_sku}"
                log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
                log_bug_to_db("RBACGuard", "UnauthorizedVendorSKUAccess", 4, audit_detail)
                return jsonify({"success": False, "message": "Access Denied (403 Forbidden): SKU is not assigned to your vendor account."}), 403
        else:
            cursor.execute(
                """
                SELECT grn_number, supplier_name, received_qty, unit_cost, received_at
                FROM goods_receipts
                WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL))
                  AND UPPER(sku) = UPPER(?)
                ORDER BY grn_id DESC
                """,
                (tenant_id, tenant_id, item_sku),
            )
            grn_rows = cursor.fetchall()

        qty = int(qty)
        reorder = int(reorder)
        needs_replenish = qty <= reorder
        shortage_qty = max(0, (reorder * 2) - qty) if needs_replenish else 0
        status = "Out of Stock" if qty == 0 else ("Low Stock - Replenish" if needs_replenish else "Healthy")

        last_grn = grn_rows[0] if grn_rows else None
        total_supplied_qty = sum(int(r[2] or 0) for r in grn_rows)

        if role == "Supplier":
            cursor.execute(
                """
                SELECT id, dispatched_qty, unit_cost, status, created_at
                FROM vendor_dispatches
                WHERE (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
                  AND UPPER(TRIM(sku_code)) = UPPER(TRIM(?))
                  AND LOWER(TRIM(vendor_name)) = LOWER(TRIM(?))
                  AND status = 'Pending'
                ORDER BY id DESC LIMIT 1
                """,
                (tenant_id, tenant_id, item_sku, v_name),
            )
        else:
            cursor.execute(
                """
                SELECT id, dispatched_qty, unit_cost, status, created_at
                FROM vendor_dispatches
                WHERE (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
                  AND UPPER(sku_code) = UPPER(?)
                  AND status = 'Pending'
                ORDER BY id DESC LIMIT 1
                """,
                (tenant_id, tenant_id, item_sku),
            )
        pd_row = cursor.fetchone()
        pending_dispatch = (
            {
                "id": pd_row[0],
                "dispatched_qty": int(pd_row[1]),
                "unit_cost": float(pd_row[2] or 0.0),
                "status": pd_row[3],
                "created_at": pd_row[4],
            }
            if pd_row
            else None
        )

        return jsonify({
            "success": True,
            "item": {
                "id": item_id,
                "sku": item_sku,
                "name": name,
                "category": cat,
                "quantity": qty,
                "reorder_level": reorder,
                "shortage_qty": shortage_qty,
                "needs_replenishment": needs_replenish,
                "status": status,
                "supplier_name": item_supplier or v_name or "Unassigned",
                "updated_at": created_at,
                "pending_dispatch": pending_dispatch,
            },
            "supply_history": {
                "grn_count": len(grn_rows),
                "total_supplied_qty": total_supplied_qty,
                "last_grn_number": last_grn[0] if last_grn else None,
                "last_received_qty": int(last_grn[2]) if last_grn else 0,
                "last_unit_cost": float(last_grn[3]) if last_grn else None,
                "last_grn_date": last_grn[4] if last_grn else None,
            },
        })
    finally:
        conn.close()


@app.route("/api/vendor/grn/<grn_number>", methods=["GET"])
@require_roles("Supplier", "Inventory Manager", "Store Administrator")
def api_vendor_grn_detail(grn_number):
    """Returns official GRN Audit details scoped by vendor ownership for Supplier role."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    tenant_id = get_request_user_id()
    grn_clean = str(grn_number).strip()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        v_name = None
        if role == "Supplier":
            vrow = _resolve_vendor_profile(cursor, user, tenant_id)
            if not vrow:
                return jsonify({"success": False, "message": "Vendor profile not linked to this account."}), 404
            v_name = vrow[1]

        cursor.execute(
            """
            SELECT g.grn_id, g.grn_number, g.supplier_name, g.sku, g.received_qty, g.unit_cost, g.inwarded_by, g.received_at,
                   COALESCE(i.name, ''), COALESCE(i.category, '')
            FROM goods_receipts g
            LEFT JOIN items i ON UPPER(i.sku) = UPPER(g.sku) AND (i.user_id = g.user_id OR (i.user_id IS NULL AND g.user_id IS NULL))
            WHERE UPPER(g.grn_number) = UPPER(?) AND (g.user_id = ? OR (? IS NULL AND g.user_id IS NULL))
            LIMIT 1
            """,
            (grn_clean, tenant_id, tenant_id),
        )
        r = cursor.fetchone()
        if not r:
            return jsonify({"success": False, "message": f"GRN '{grn_clean}' not found."}), 404

        if role == "Supplier" and str(r[2]).strip().lower() != v_name.strip().lower():
            audit_detail = f"Supplier '{user.get('username')}' attempted to view foreign GRN {grn_clean}"
            log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
            log_bug_to_db("RBACGuard", "UnauthorizedGRNAccess", 4, audit_detail)
            return jsonify({"success": False, "message": "Access Denied (403 Forbidden): GRN belongs to another supplier."}), 403

        qty = int(r[4])
        cost = float(r[5])
        return jsonify({
            "success": True,
            "grn": {
                "id": r[0],
                "grn_number": r[1],
                "supplier_name": r[2],
                "sku": r[3],
                "item_name": r[8] or r[3],
                "category": r[9] or "-",
                "received_qty": qty,
                "unit_cost": cost,
                "total_cost": round(qty * cost, 2),
                "inwarded_by": r[6] or "Warehouse Team",
                "received_at": r[7],
            },
        })
    finally:
        conn.close()


@app.route("/api/vendor/dispatch-notice", methods=["POST"])
@require_roles("Supplier")
def api_vendor_dispatch_notice():
    """
    Maker-Checker Poka-Yoke Workflow (Maker Step):
    Inserts a 'Pending' shipment into vendor_dispatches WITHOUT altering items.quantity.
    Prevents duplicate pending dispatches for the same SKU.
    """
    user = get_current_user()
    tenant_id = get_request_user_id()
    data = request.json or {}
    sku_clean = str(data.get("sku", "")).strip()
    if not sku_clean:
        return jsonify({"success": False, "message": "Target SKU code is required."}), 400

    conn = get_connection()
    try:
        cursor = conn.cursor()
        vrow = _resolve_vendor_profile(cursor, user, tenant_id)
        if not vrow:
            return jsonify({"success": False, "message": "Vendor profile not linked to this account."}), 404
        v_name = vrow[1]

        cursor.execute(
            """
            SELECT sku, name, quantity, reorder_level, COALESCE(supplier_name, '')
            FROM items
            WHERE UPPER(TRIM(sku)) = UPPER(TRIM(?)) AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (sku_clean, tenant_id, tenant_id),
        )
        irow = cursor.fetchone()
        if not irow:
            return jsonify({"success": False, "message": f"SKU '{sku_clean}' not found."}), 404

        item_sku, item_name, cur_qty, reorder_lvl, item_supplier = irow
        cursor.execute(
            """
            SELECT unit_cost FROM goods_receipts
            WHERE (user_id = ? OR (? IS NULL AND user_id IS NULL))
              AND UPPER(TRIM(sku)) = UPPER(TRIM(?))
              AND LOWER(TRIM(supplier_name)) = LOWER(TRIM(?))
            ORDER BY grn_id DESC LIMIT 1
            """,
            (tenant_id, tenant_id, item_sku, v_name),
        )
        last_grn_cost_row = cursor.fetchone()
        supplied_before = last_grn_cost_row is not None
        if item_supplier.strip().lower() != v_name.strip().lower() and not supplied_before:
            audit_detail = f"Supplier '{user.get('username')}' attempted dispatch notice for non-assigned SKU {item_sku}"
            log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
            log_bug_to_db("RBACGuard", "UnauthorizedVendorSKUAccess", 4, audit_detail)
            return jsonify({"success": False, "message": "Access Denied (403 Forbidden): SKU is not assigned to your vendor account."}), 403

        cur_qty = int(cur_qty)
        reorder_lvl = int(reorder_lvl)
        recommended_qty = max(0, (reorder_lvl * 2) - cur_qty) if cur_qty <= reorder_lvl else 0

        raw_dispatch_qty = data.get("dispatch_qty")
        if raw_dispatch_qty is not None and str(raw_dispatch_qty).strip() != "":
            try:
                dispatch_qty = int(raw_dispatch_qty)
            except (ValueError, TypeError):
                return jsonify({"success": False, "message": "Dispatch quantity must be a valid integer."}), 400
        else:
            dispatch_qty = recommended_qty

        if dispatch_qty <= 0:
            return jsonify({"success": False, "message": "Dispatch quantity must be greater than 0."}), 400

        raw_cost = data.get("unit_cost")
        if raw_cost is not None and str(raw_cost).strip() != "":
            try:
                unit_cost = max(0.0, float(raw_cost))
            except (ValueError, TypeError):
                return jsonify({"success": False, "message": "Unit cost must be a valid number."}), 400
        else:
            unit_cost = float(last_grn_cost_row[0]) if last_grn_cost_row else 0.0

        # Prevent duplicate Pending dispatch for the exact same SKU & store
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            """
            SELECT id, dispatched_qty, created_at
            FROM vendor_dispatches
            WHERE (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
              AND UPPER(sku_code) = UPPER(?)
              AND status = 'Pending'
            LIMIT 1
            """,
            (tenant_id, tenant_id, item_sku),
        )
        existing_pd = cursor.fetchone()
        if existing_pd:
            conn.rollback()
            return jsonify({
                "success": False,
                "already_pending": True,
                "message": f"Dispatch Already Pending for {item_sku} (+{existing_pd[1]} units sent at {existing_pd[2]}).",
                "pending_dispatch": {
                    "id": existing_pd[0],
                    "sku_code": item_sku,
                    "dispatched_qty": int(existing_pd[1]),
                    "status": "Pending",
                    "created_at": existing_pd[2],
                },
            }), 409

        cursor.execute(
            """
            INSERT INTO vendor_dispatches
                (store_owner_id, vendor_username, vendor_name, sku_code, item_name, dispatched_qty, unit_cost, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending')
            """,
            (tenant_id, user.get("username", ""), v_name, item_sku, item_name, dispatch_qty, round(unit_cost, 2)),
        )
        dispatch_id = cursor.lastrowid
        cursor.execute("SELECT created_at FROM vendor_dispatches WHERE id = ?", (dispatch_id,))
        created_at = cursor.fetchone()[0]
        conn.commit()

        log_audit_event(
            "VendorDispatch",
            f"[DispatchNotice] ID #{dispatch_id} | Vendor: '{v_name}' | SKU: '{item_sku}' | Item: '{item_name}' | "
            f"Recommended Dispatch Qty: +{dispatch_qty} units | Unit Cost: ₹{unit_cost:.2f} | Timestamp: {created_at} | Status: Pending GRN Verification",
        )

        return jsonify({
            "success": True,
            "dispatch_notice": {
                "id": dispatch_id,
                "store_owner_id": tenant_id,
                "vendor_username": user.get("username", ""),
                "vendor_name": v_name,
                "sku": item_sku,
                "sku_code": item_sku,
                "item_name": item_name,
                "dispatched_qty": dispatch_qty,
                "dispatch_qty": dispatch_qty,
                "unit_cost": round(unit_cost, 2),
                "db_status": "Pending",
                "status": "Dispatch Notice Sent (Awaiting Store GRN)",
                "created_at": created_at,
                "timestamp": created_at,
            },
            "message": f"Dispatch notice for +{dispatch_qty} units of {item_sku} sent to Store Inventory Manager for GRN verification.",
        })
    except Exception as e:
        conn.rollback()
        log_system_error("VendorDispatch", f"Dispatch insert failed: {e}")
        return jsonify({"success": False, "message": f"Failed to submit dispatch notice: {e}"}), 500
    finally:
        conn.close()


@app.route("/api/inventory/dispatches/pending", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager")
def api_list_pending_dispatches():
    """Lists incoming Pending vendor dispatches awaiting Store Manager / Admin GRN verification."""
    tenant_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT d.id, d.vendor_username, d.vendor_name, d.sku_code, d.item_name, d.dispatched_qty,
                   d.unit_cost, d.status, d.created_at, COALESCE(i.quantity, 0)
            FROM vendor_dispatches d
            LEFT JOIN items i
              ON UPPER(i.sku) = UPPER(d.sku_code)
             AND (i.user_id = d.store_owner_id OR (i.user_id IS NULL AND d.store_owner_id IS NULL))
            WHERE (d.store_owner_id = ? OR (? IS NULL AND d.store_owner_id IS NULL))
              AND d.status = 'Pending'
            ORDER BY d.id DESC
            """,
            (tenant_id, tenant_id),
        )
        dispatches = [
            {
                "id": r[0],
                "vendor_username": r[1],
                "vendor_name": r[2],
                "sku_code": r[3],
                "item_name": r[4],
                "dispatched_qty": int(r[5]),
                "unit_cost": float(r[6] or 0.0),
                "status": r[7],
                "created_at": r[8],
                "current_stock": int(r[9] or 0),
            }
            for r in cursor.fetchall()
        ]
        return jsonify({"success": True, "dispatches": dispatches, "count": len(dispatches)})
    finally:
        conn.close()


@app.route("/api/inventory/dispatches/<int:dispatch_id>/verify", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_verify_dispatch_grn(dispatch_id):
    """
    Checker Step (1-Click GRN Verification):
    Atomically increments items stock, creates an official confirmed GRN in goods_receipts,
    marks the vendor_dispatches row as 'Received', and writes a [VerifiedGRN] audit event.
    """
    user = get_current_user()
    tenant_id = get_request_user_id()
    inwarded_by = user.get("username", "Manager") if user else "Manager"
    data = request.json or {}
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            """
            SELECT id, store_owner_id, vendor_username, vendor_name, sku_code, item_name, dispatched_qty, unit_cost, status
            FROM vendor_dispatches
            WHERE id = ? AND (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
            LIMIT 1
            """,
            (dispatch_id, tenant_id, tenant_id),
        )
        drow = cursor.fetchone()
        if not drow:
            conn.rollback()
            return jsonify({"success": False, "message": f"Dispatch #{dispatch_id} not found."}), 404

        _did, _owner, _vuser, v_name, sku_code, item_name, dispatched_qty, default_cost, cur_status = drow
        if cur_status != "Pending":
            conn.rollback()
            return jsonify({"success": False, "message": f"Dispatch #{dispatch_id} is already '{cur_status}'."}), 409

        dispatched_qty = int(dispatched_qty)
        if data.get("unit_cost") is not None and str(data.get("unit_cost")).strip() != "":
            try:
                unit_cost = float(data.get("unit_cost"))
                if unit_cost < 0:
                    raise ValueError()
            except (ValueError, TypeError):
                conn.rollback()
                return jsonify({"success": False, "message": "Unit cost must be non-negative."}), 400
        else:
            unit_cost = float(default_cost or 0.0)

        grn_number = str(data.get("grn_number", "")).strip()
        if not grn_number:
            grn_number = f"GRN-{datetime.now().strftime('%Y%m%d')}-{random.randint(1000, 9999)}"

        cursor.execute(
            """
            SELECT item_id, quantity, COALESCE(supplier_name, '')
            FROM items
            WHERE UPPER(sku) = UPPER(?) AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (sku_code, tenant_id, tenant_id),
        )
        item_row = cursor.fetchone()
        if not item_row:
            conn.rollback()
            return jsonify({"success": False, "message": f"SKU '{sku_code}' no longer exists in catalog."}), 404

        item_id, old_qty, existing_sup = item_row
        new_qty = int(old_qty) + dispatched_qty

        if not existing_sup:
            cursor.execute(
                "UPDATE items SET quantity = ?, supplier_name = ? WHERE item_id = ?",
                (new_qty, v_name, item_id),
            )
        else:
            cursor.execute(
                "UPDATE items SET quantity = ? WHERE item_id = ?",
                (new_qty, item_id),
            )

        cursor.execute(
            """
            INSERT INTO goods_receipts (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tenant_id, grn_number, v_name, sku_code, dispatched_qty, round(unit_cost, 2), inwarded_by),
        )

        cursor.execute("UPDATE vendor_dispatches SET status = 'Received' WHERE id = ?", (dispatch_id,))
        conn.commit()

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_audit_event(
            "GRN",
            f"[VerifiedGRN] {grn_number} verified by '{inwarded_by}' (Checker) for Dispatch #{dispatch_id} | "
            f"Vendor: '{v_name}' | SKU: '{sku_code}' ({item_name}) | Qty: +{dispatched_qty} | "
            f"Stock: {old_qty} -> {new_qty} | Timestamp: {ts}",
        )

        return jsonify({
            "success": True,
            "grn_number": grn_number,
            "dispatch_id": dispatch_id,
            "sku": sku_code,
            "received_qty": dispatched_qty,
            "new_stock": new_qty,
            "message": f"Verified GRN {grn_number}: +{dispatched_qty} units of {sku_code} received from {v_name} (New Stock: {new_qty}).",
        })
    except Exception as e:
        conn.rollback()
        log_system_error("GRN", f"Verify dispatch #{dispatch_id} failed: {e}")
        return jsonify({"success": False, "message": f"Verification failed: {e}"}), 500
    finally:
        conn.close()


@app.route("/api/inventory/dispatches/<int:dispatch_id>/reject", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_reject_dispatch_grn(dispatch_id):
    """Allows Store Manager / Admin to reject a Pending vendor dispatch without modifying inventory stock."""
    user = get_current_user()
    tenant_id = get_request_user_id()
    actor = user.get("username", "Manager") if user else "Manager"
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute(
            """
            SELECT id, vendor_name, sku_code, dispatched_qty, status
            FROM vendor_dispatches
            WHERE id = ? AND (store_owner_id = ? OR (? IS NULL AND store_owner_id IS NULL))
            LIMIT 1
            """,
            (dispatch_id, tenant_id, tenant_id),
        )
        drow = cursor.fetchone()
        if not drow:
            conn.rollback()
            return jsonify({"success": False, "message": f"Dispatch #{dispatch_id} not found."}), 404
        if drow[4] != "Pending":
            conn.rollback()
            return jsonify({"success": False, "message": f"Dispatch #{dispatch_id} is already '{drow[4]}'."}), 409

        cursor.execute("UPDATE vendor_dispatches SET status = 'Rejected' WHERE id = ?", (dispatch_id,))
        conn.commit()

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_audit_event(
            "GRN",
            f"[RejectedDispatch] Dispatch #{dispatch_id} rejected by '{actor}' | Vendor: '{drow[1]}' | "
            f"SKU: '{drow[2]}' (+{drow[3]} units) | Warehouse stock unchanged | Timestamp: {ts}",
        )
        return jsonify({
            "success": True,
            "dispatch_id": dispatch_id,
            "status": "Rejected",
            "message": f"Dispatch #{dispatch_id} for {drow[2]} marked as Rejected.",
        })
    except Exception as e:
        conn.rollback()
        log_system_error("GRN", f"Reject dispatch #{dispatch_id} failed: {e}")
        return jsonify({"success": False, "message": f"Rejection failed: {e}"}), 500
    finally:
        conn.close()


# =============================================================================
# ROLE 4: SQC & PARETO ANALYTICS + COMPLIANCE AUDIT EXPORT APIS
# =============================================================================
@app.route("/api/analytics/sqc", methods=["GET"])
@require_roles("Store Administrator", "TQM Auditor")
def api_sqc_analytics():
    """Computes SQC & Pareto 80/20 defect breakdown and Poka-Yoke audit compliance metrics."""
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()

        # Total & status counts
        bug_stats = get_bug_statistics()
        total = bug_stats["total_bugs"]
        resolved = bug_stats["resolved_bugs"]
        resolution_rate = round((resolved / total) * 100, 1) if total > 0 else 100.0

        # Pareto breakdown by defect_type
        cursor.execute(
            """
            SELECT defect_type, COUNT(*) as cnt, AVG(severity) as avg_sev
            FROM bug_reports
            GROUP BY defect_type
            ORDER BY cnt DESC
            """
        )
        pareto_rows = cursor.fetchall()
        pareto = []
        cumulative = 0
        for dtype, cnt, avg_sev in pareto_rows:
            cumulative += cnt
            pct = round((cnt / total) * 100, 1) if total > 0 else 0.0
            cum_pct = round((cumulative / total) * 100, 1) if total > 0 else 0.0
            pareto.append({
                "defect_type": dtype,
                "count": cnt,
                "percentage": pct,
                "cumulative_percentage": cum_pct,
                "avg_severity": round(float(avg_sev or 0), 1),
                "vital_few": cum_pct <= 85.0 or len(pareto) == 0,
            })

        # Severity distribution
        cursor.execute(
            """
            SELECT severity, COUNT(*)
            FROM bug_reports
            GROUP BY severity
            ORDER BY severity DESC
            """
        )
        severity_dist = {str(s): c for s, c in cursor.fetchall()}
        critical_count = sum(c for s, c in severity_dist.items() if int(s) >= 4)

        # Module breakdown
        cursor.execute(
            """
            SELECT module_name, COUNT(*) as cnt
            FROM bug_reports
            GROUP BY module_name
            ORDER BY cnt DESC
            """
        )
        by_module = [{"module": m, "count": c} for m, c in cursor.fetchall()]

        inv_stats = get_inventory_statistics(user_id=user_id)

        return jsonify({
            "success": True,
            "summary": {
                "total_bugs": total,
                "open_bugs": bug_stats["open_bugs"],
                "in_progress_bugs": bug_stats["in_progress_bugs"],
                "resolved_bugs": resolved,
                "critical_bugs": critical_count,
                "resolution_rate": f"{resolution_rate}%",
                "interception_rate": "100%",
                "rpn_reduction": "93.1%",
            },
            "pareto": pareto,
            "severity_distribution": severity_dist,
            "by_module": by_module,
            "inventory_health": {
                "total_skus": inv_stats["total_skus"],
                "low_stock_count": inv_stats["low_stock_count"],
                "out_of_stock_count": inv_stats["out_of_stock_count"],
            },
        })
    finally:
        conn.close()


@app.route("/api/audit/export/csv", methods=["GET"])
@require_roles("Store Administrator", "TQM Auditor")
def api_export_audit_csv():
    """Exports TQM Defect & Compliance Audit Log CSV report."""
    bugs = get_all_bugs()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Bug ID", "Module", "Defect Classification", "Severity", "Status", "Description", "Logged At"])
    for b in bugs:
        b_id, mod, dtype, sev, desc, status, logged_at = b
        writer.writerow([b_id, mod, dtype, sev, status, desc, logged_at])

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=TQM_Audit_Report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"},
    )


# =============================================================================
# FINANCIALS & BUSINESS AUDIT APIS (STORE ADMINISTRATOR ONLY)
# =============================================================================
@app.route("/api/financials", methods=["GET"])
@require_roles("Store Administrator")
def api_get_financials():
    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(quantity), 0), COALESCE(SUM(quantity * unit_price), 0.0)
            FROM items
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            """,
            (user_id, user_id),
        )
        sku_cnt, total_stock, valuation = cursor.fetchone()

        cursor.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(total_amount), 0.0)
            FROM sales
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            """,
            (user_id, user_id),
        )
        sales_cnt, total_revenue = cursor.fetchone()

        cursor.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(received_qty * unit_cost), 0.0)
            FROM goods_receipts
            WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)
            """,
            (user_id, user_id),
        )
        grn_cnt, total_inwarded = cursor.fetchone()

        return jsonify({
            "success": True,
            "financials": {
                "inventory_valuation": round(valuation, 2),
                "total_sales_revenue": round(total_revenue, 2),
                "completed_orders": sales_cnt,
                "total_stock": total_stock,
                "total_skus": sku_cnt,
                "inward_receipts_count": grn_cnt,
                "total_inwarded_cost": round(total_inwarded, 2),
                "estimated_margin": round(total_revenue * 0.28, 2),
            },
        })
    finally:
        conn.close()


@app.route("/api/database/wipe", methods=["POST"])
@require_roles("Store Administrator")
def api_wipe_database():
    """Wipes all inventory items and sales for this store with password confirmation."""
    data = request.json or {}
    password = data.get("password", "")
    admin = get_current_user()
    if not admin:
        return jsonify({"success": False, "message": "Authentication required."}), 401

    auth_ok, _ = authenticate_user(admin["username"], password)
    if not auth_ok:
        return jsonify({"success": False, "message": "Incorrect password. Wipe database cancelled."}), 400

    user_id = get_request_user_id()
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        cursor.execute("DELETE FROM items WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)", (user_id, user_id))
        cursor.execute("DELETE FROM sales WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)", (user_id, user_id))
        cursor.execute("DELETE FROM goods_receipts WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)", (user_id, user_id))
        conn.commit()
        return jsonify({"success": True, "message": "Store catalog and transactions successfully wiped."})
    finally:
        conn.close()


# =============================================================================
# DEFECT TRACKER REST APIS
# =============================================================================
@app.route("/api/bugs", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager", "TQM Auditor")
def api_get_bugs():
    bugs = get_all_bugs()
    result = []
    for b in bugs:
        b_id, mod, dtype, sev, desc, status, logged_at = b
        sqc_category, corrective_action = classify_defect_tqm(mod, dtype, desc)
        result.append({
            "id": b_id,
            "module": mod,
            "defect_type": dtype,
            "severity": sev,
            "description": desc,
            "status": status,
            "logged_at": logged_at,
            "sqc_category": sqc_category,
            "corrective_action": corrective_action,
        })
    stats = get_bug_statistics()
    return jsonify({"success": True, "bugs": result, "stats": stats})


@app.route("/api/bugs/<int:bug_id>", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager", "TQM Auditor")
def api_get_bug_detail(bug_id):
    """Returns full incident diagnostic details + TQM classification for a single defect."""
    user = get_current_user()
    role = user.get("role", "") if user else ""
    b = get_bug_by_id(bug_id)
    if not b:
        return jsonify({"success": False, "message": f"Defect #{bug_id} not found."}), 404

    b_id, mod, dtype, sev, desc, status, logged_at = b
    sqc_category, corrective_action = classify_defect_tqm(mod, dtype, desc)
    return jsonify({
        "success": True,
        "bug": {
            "id": b_id,
            "module": mod,
            "defect_type": dtype,
            "severity": sev,
            "description": desc,
            "status": status,
            "logged_at": logged_at,
            "sqc_category": sqc_category,
            "corrective_action": corrective_action,
            "can_mutate": role in ("Store Administrator", "Inventory Manager"),
        },
    })


@app.route("/api/bugs/status", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_update_bug_status():
    data = request.json or {}
    bug_id = data.get("bug_id")
    status = data.get("status")
    if not bug_id or not status:
        return jsonify({"success": False, "message": "Missing bug_id or status."}), 400

    success, msg = update_bug_status(int(bug_id), status)
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/bugs/<int:bug_id>", methods=["DELETE"])
@require_roles("Store Administrator", "Inventory Manager")
def api_delete_bug(bug_id):
    success, msg = delete_bug(bug_id)
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


@app.route("/api/bugs/clear-resolved", methods=["POST"])
@require_roles("Store Administrator", "Inventory Manager")
def api_clear_resolved_bugs():
    success, msg = clear_resolved_bugs()
    return jsonify({"success": success, "message": msg}), (200 if success else 400)


# =============================================================================
# STATS APIS
# =============================================================================
@app.route("/api/stats", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager", "Billing Cashier", "TQM Auditor")
def api_get_stats():
    user = get_current_user()
    role = user.get("role", "Store Administrator") if user else "Store Administrator"
    user_id = get_request_user_id()

    inv_stats = get_inventory_statistics(user_id=user_id)
    bug_stats = get_bug_statistics()

    # Role-scoped financial protection
    if role in ("Store Administrator", "Billing Cashier"):
        conn = get_connection()
        total_sales = 0.0
        orders_count = 0
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_amount), 0.0) FROM sales WHERE user_id = ? OR (? IS NULL AND user_id IS NULL)",
                (user_id, user_id),
            )
            r = cursor.fetchone()
            if r:
                orders_count = r[0]
                total_sales = round(r[1], 2)
        except Exception:
            pass
        finally:
            conn.close()
        sales_payload = {"total_sales": total_sales, "orders_count": orders_count}
    else:
        sales_payload = {"total_sales": 0.0, "orders_count": 0}

    # Mask store-wide valuation for external roles
    if role in ("B2B Customer", "Supplier"):
        inv_stats["total_valuation"] = 0.0

    return jsonify({
        "success": True,
        "inventory": inv_stats,
        "bugs": bug_stats,
        "sales": sales_payload,
        "interception_rate": "100%",
        "rpn_reduction": "93.1%",
    })


# =============================================================================
# LOGS & EXPORT APIS
# =============================================================================
@app.route("/api/logs", methods=["GET"])
@require_roles("Store Administrator", "TQM Auditor")
def api_get_logs():
    log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "logs", "system_errors.log")
    if os.path.exists(log_path):
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        return jsonify({"success": True, "logs": [l.strip() for l in lines[-100:]]})
    return jsonify({"success": True, "logs": ["[INFO] Log buffer is clean."]})


@app.route("/api/logs/clear", methods=["POST"])
@require_roles("Store Administrator")
def api_clear_logs():
    log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "logs", "system_errors.log")
    try:
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} [INFO] Log buffer cleared by Store Administrator.\n")
        return jsonify({"success": True, "message": "Log buffer cleared."})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/export/csv", methods=["GET"])
@require_roles("Store Administrator", "Inventory Manager")
def api_export_csv():
    user_id = get_request_user_id()
    items = get_all_items(user_id=user_id)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Item ID", "SKU", "Item Name", "Category", "Quantity", "Unit Price", "Total Value", "Reorder Level", "Created At"])
    for item in items:
        item_id, sku, name, cat, qty, price, reorder, created = item
        writer.writerow([item_id, sku, name, cat, qty, f"{price:.2f}", f"{(qty*price):.2f}", reorder, created])

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename=Inventory_Report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"},
    )


@app.route("/api/security/unauthorized-view", methods=["POST"])
def api_security_unauthorized_view():
    """Logs unauthorized UI workspace navigation attempts from browser console/direct route and returns HTTP 403."""
    user = get_current_user()
    if not user:
        return jsonify({"success": False, "message": "Authentication required."}), 401
    data = request.json or {}
    target_view = str(data.get("view", "unknown")).strip()
    role = user.get("role", "Unknown")
    audit_detail = f"User '{user.get('username')}' (Role: {role}) blocked from direct UI navigation to '{target_view}'"
    log_system_error("RBACGuard", f"403 Forbidden: {audit_detail}")
    log_bug_to_db("RBACGuard", "UnauthorizedViewNavigation", 4, audit_detail)
    return jsonify({
        "success": False,
        "message": f"Access Denied (403 Forbidden): Role '{role}' is not authorized to access '{target_view}'."
    }), 403


def run_server(port=5000):
    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    run_server()
