import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from app.database import get_connection
from app.bug_tracker import log_bug_to_db, log_system_error, log_audit_event

STANDARD_CATEGORIES = (
    "Electronics",
    "Peripherals",
    "Accessories",
    "Networking",
    "Audio",
    "Storage",
    "Display",
    "Office Supplies",
    "General",
)

_KEYBOARD_MASH_SUBSTRINGS = (
    "asdf", "sdfg", "dfgh", "fghj", "ghjk", "hjkl",
    "qwer", "wert", "erty", "rtyu", "tyui", "yuio", "uiop",
    "zxcv", "xcvb", "cvbn", "vbnm", "hjgf", "qwrt",
)


def validate_category(category: str) -> str:
    """
    Poka-Yoke Category Standardization Check:
    Rejects blank, short, symbol-only, or gibberish category names (e.g., 'hjgf').
    Normalizes matching standard categories cleanly.
    """
    cat = " ".join(str(category or "").strip().split())
    if not cat:
        raise ValueError("Category cannot be blank.")

    for std in STANDARD_CATEGORIES:
        if cat.lower() == std.lower():
            return std

    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 &/\-]{2,49}", cat):
        raise ValueError(
            f"Invalid category '{cat}'. Category must be at least 3 alphabetic characters "
            "without random symbols and follow naming standards."
        )

    alpha_chars = [c for c in cat if c.isalpha()]
    if len(alpha_chars) < 3:
        raise ValueError(
            f"Invalid category '{cat}'. Must contain at least 3 alphabetic characters."
        )

    lower_cat = cat.lower()
    if any(mash in lower_cat for mash in _KEYBOARD_MASH_SUBSTRINGS):
        raise ValueError(
            f"Invalid category '{cat}'. Gibberish or keyboard-mash entries are blocked by Poka-Yoke rules."
        )

    if re.search(r"([a-z])\1\1", lower_cat):
        raise ValueError(
            f"Invalid category '{cat}'. Repeated-character gibberish is not permitted."
        )

    tokens = re.findall(r"[A-Za-z]+", cat)
    for tok in tokens:
        if len(tok) >= 3 and not any(ch in "aeiouyAEIOUY" for ch in tok):
            raise ValueError(
                f"Invalid category '{cat}'. Category words must follow valid naming standards (no gibberish like '{tok}')."
            )

    return cat


def validate_unit_price(unit_price) -> float:
    """Enforces unit_price > 0 and at most 2 decimal places."""
    raw = str(unit_price).strip()
    try:
        dec = Decimal(raw)
    except InvalidOperation:
        raise ValueError("Unit price must be a valid number.")

    if not dec.is_finite() or dec <= 0:
        raise ValueError("Unit price must be strictly greater than 0.")

    if dec.normalize().as_tuple().exponent < -2:
        raise ValueError("Unit price can have at most 2 decimal places (Poka-Yoke boundary violation).")

    return round(float(dec), 2)


def validate_item_data(sku: str, name: str, category: str, quantity: str, unit_price: str, reorder_level: str = "5"):
    """
    Poka-Yoke Validation Layer (Q09 Target):
    Prevents bad data entry before interacting with SQLite.
    """
    sku = str(sku).strip()
    name = str(name).strip()

    # 1. SKU Format Check: Pattern 'SKU-XXXX' (alphanumeric 3 to 8 chars)
    if not re.match(r"^SKU-[A-Z0-9]{3,8}$", sku):
        raise ValueError("Invalid SKU format. Must match pattern 'SKU-XXXX' (e.g., SKU-101, SKU-AB01).")

    # 2. Item Name & Standardized Category Validation
    if not name or len(name) < 2:
        raise ValueError("Item name must be at least 2 characters long.")
    category = validate_category(category)

    # 3. Numeric & Boundary Checks
    try:
        qty = int(quantity)
    except ValueError:
        raise ValueError("Quantity must be a valid integer.")

    if qty < 0:
        raise ValueError("Quantity cannot be negative (Poka-Yoke lower limit violation).")

    price = validate_unit_price(unit_price)

    try:
        reorder = int(reorder_level)
    except ValueError:
        raise ValueError("Reorder level must be an integer.")

    if reorder < 0:
        raise ValueError("Reorder level cannot be negative.")

    return sku, name, category, qty, price, reorder


def add_or_merge_item(
    sku,
    name,
    category,
    quantity,
    unit_price,
    reorder_level="5",
    user_id=None,
    supplier_name="",
    confirm_merge=True,
    update_pricing=False,
    actor_username="",
):
    """
    Poka-Yoke Catalog Deduplication & Smart Stock Merging:
    - Scenario A (Case-insensitive, whitespace-trimmed name match for store):
      If confirm_merge is False, returns requires_confirmation=True with existing item details.
      If confirm_merge is True, atomically increments existing stock (existing_qty + qty),
      updates price/reorder ONLY when update_pricing=True, and logs merge in system_errors.log.
    - Scenario B (Different name, duplicate SKU):
      Blocks entry with Duplicate SKU warning and logs defect in bug_reports.
    - Otherwise inserts a brand-new item atomically.
    """
    conn = None
    try:
        v_sku, v_name, v_cat, v_qty, v_price, v_reorder = validate_item_data(
            sku, name, category, quantity, unit_price, reorder_level
        )
        v_supplier = str(supplier_name or "").strip()
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")

        # 1. Scenario A: Case-insensitive & whitespace-trimmed Item Name deduplication check
        cursor.execute(
            """
            SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, COALESCE(supplier_name, '')
            FROM items
            WHERE LOWER(TRIM(name)) = LOWER(TRIM(?))
              AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (v_name, user_id, user_id),
        )
        name_row = cursor.fetchone()
        if name_row:
            ex_id, ex_sku, ex_name, ex_cat, ex_qty, ex_price, ex_reorder, ex_sup = name_row
            if confirm_merge is False:
                conn.rollback()
                return {
                    "success": False,
                    "requires_confirmation": True,
                    "conflict_type": "duplicate_name",
                    "message": (
                        f"Item '{ex_name}' ({ex_sku}) already exists in your catalog. "
                        f"Do you want to add +{v_qty} units to its existing stock?"
                    ),
                    "existing_item": {
                        "id": ex_id,
                        "sku": ex_sku,
                        "name": ex_name,
                        "category": ex_cat,
                        "quantity": ex_qty,
                        "unit_price": ex_price,
                        "reorder_level": ex_reorder,
                        "added_qty": v_qty,
                        "new_qty": ex_qty + v_qty,
                        "requested_price": v_price,
                        "requested_reorder": v_reorder,
                    },
                }

            new_qty = ex_qty + v_qty

            cursor.execute(
                """
                UPDATE items
                SET quantity = ?
                WHERE item_id = ?
                """,
                (new_qty, ex_id),
            )
            conn.commit()

            actor = actor_username or "System"
            log_audit_event(
                "StockMerge",
                f"Merged +{v_qty} units into '{ex_name}' ({ex_sku}) by '{actor}': "
                f"stock {ex_qty} -> {new_qty} (category='{ex_cat}', price=₹{ex_price:.2f} preserved).",
            )
            return {
                "success": True,
                "merged": True,
                "sku": ex_sku,
                "message": (
                    f"Stock merged into existing item '{ex_name}' ({ex_sku}): "
                    f"+{v_qty} units added (New Stock: {new_qty}). Master category & pricing preserved."
                ),
                "item": {
                    "id": ex_id,
                    "sku": ex_sku,
                    "name": ex_name,
                    "category": ex_cat,
                    "quantity": new_qty,
                    "unit_price": ex_price,
                    "reorder_level": ex_reorder,
                    "supplier_name": ex_sup,
                    "total_value": round(new_qty * ex_price, 2),
                },
            }

        # 2. Scenario B: Different name, duplicate SKU check
        cursor.execute(
            """
            SELECT item_id, sku, name
            FROM items
            WHERE UPPER(TRIM(sku)) = UPPER(TRIM(?))
              AND (user_id = ? OR (? IS NULL AND user_id IS NULL))
            LIMIT 1
            """,
            (v_sku, user_id, user_id),
        )
        sku_row = cursor.fetchone()
        if sku_row:
            conn.rollback()
            msg = (
                f"Duplicate SKU Code detected: SKU '{sku_row[1]}' already exists "
                f"for item '{sku_row[2]}'."
            )
            log_system_error("InventoryLogic", msg)
            log_bug_to_db("InventoryCRUD", "DuplicateSKU", 4, f"Attempted '{v_name}' under existing SKU '{v_sku}': {msg}")
            return {
                "success": False,
                "duplicate_sku": True,
                "message": msg,
            }

        # 3. Unique item: Insert new record atomically
        cursor.execute(
            """
            INSERT INTO items (user_id, sku, name, category, quantity, unit_price, reorder_level, supplier_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, v_sku, v_name, v_cat, v_qty, v_price, v_reorder, v_supplier),
        )
        new_id = cursor.lastrowid
        conn.commit()
        log_audit_event(
            "InventoryAdd",
            f"Added verified item '{v_name}' ({v_sku}) by '{actor_username or 'System'}': qty={v_qty}, price=₹{v_price:.2f}.",
        )
        return {
            "success": True,
            "merged": False,
            "sku": v_sku,
            "message": "Item added successfully.",
            "item": {
                "id": new_id,
                "sku": v_sku,
                "name": v_name,
                "category": v_cat,
                "quantity": v_qty,
                "unit_price": v_price,
                "reorder_level": v_reorder,
                "total_value": round(v_qty * v_price, 2),
            },
        }
    except ValueError as ve:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        log_system_error("Validation", str(ve))
        log_bug_to_db("ValidationModule", "ValidationFailure", 2, f"Failed entry for SKU '{sku}': {ve}")
        return {"success": False, "message": str(ve)}
    except Exception as e:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        error_msg = str(e)
        if "UNIQUE constraint failed" in error_msg:
            msg = f"Duplicate SKU Code detected: Item with SKU '{sku}' already exists."
            defect_type = "DuplicateSKU"
        else:
            msg = f"Database operation failed: {error_msg}"
            defect_type = "DatabaseError"

        log_system_error("InventoryLogic", error_msg)
        log_bug_to_db("InventoryCRUD", defect_type, 4, f"SKU: {sku} | Error: {error_msg}")
        return {"success": False, "message": msg}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def add_item(sku, name, category, quantity, unit_price, reorder_level="5", user_id=None, supplier_name=""):
    """Adds a new inventory item or merges stock on duplicate item name, returning (success, message)."""
    result = add_or_merge_item(
        sku,
        name,
        category,
        quantity,
        unit_price,
        reorder_level=reorder_level,
        user_id=user_id,
        supplier_name=supplier_name,
        confirm_merge=True,
        update_pricing=False,
    )
    return bool(result.get("success")), result.get("message", "Operation failed.")


def get_all_items(user_id=None):
    """Fetches inventory items scoped to user_id, ordered consistently by SKU Code ascending."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                "SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, created_at FROM items WHERE user_id = ? ORDER BY sku ASC, item_id ASC",
                (user_id,),
            )
        else:
            cursor.execute(
                "SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, created_at FROM items ORDER BY sku ASC, item_id ASC"
            )
        rows = cursor.fetchall()
        return rows
    except Exception as e:
        log_system_error("InventoryLogic", f"Fetch error: {e}")
        return []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_all_items_extended(user_id=None):
    """Fetches inventory items including supplier_name, ordered consistently by SKU Code ascending."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute(
                "SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, COALESCE(supplier_name, ''), created_at FROM items WHERE user_id = ? ORDER BY sku ASC, item_id ASC",
                (user_id,),
            )
        else:
            cursor.execute(
                "SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, COALESCE(supplier_name, ''), created_at FROM items ORDER BY sku ASC, item_id ASC"
            )
        rows = cursor.fetchall()
        return rows
    except Exception as e:
        log_system_error("InventoryLogic", f"Extended fetch error: {e}")
        return []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def delete_item(identifier, user_id=None):
    """Safely deletes an item inside an atomic transaction, scoped to user_id if provided."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        id_str = str(identifier).strip()
        if user_id is not None:
            if id_str.isdigit():
                cursor.execute("DELETE FROM items WHERE (item_id = ? OR sku = ?) AND user_id = ?", (int(id_str), id_str, user_id))
            else:
                cursor.execute("DELETE FROM items WHERE sku = ? AND user_id = ?", (id_str, user_id))
        else:
            if id_str.isdigit():
                cursor.execute("DELETE FROM items WHERE item_id = ? OR sku = ?", (int(id_str), id_str))
            else:
                cursor.execute("DELETE FROM items WHERE sku = ?", (id_str,))

        conn.commit()
        if cursor.rowcount == 0:
            return False, f"Item '{identifier}' not found in database."
        return True, f"Item '{identifier}' deleted successfully."
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        log_system_error("InventoryLogic", f"Delete error: {e}")
        log_bug_to_db("InventoryCRUD", "DeleteFailure", 3, str(e))
        return False, str(e)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def update_stock(sku: str, delta: int = 0, user_id=None, mode: str = "delta", quantity=None, actor_username: str = ""):
    """
    Adjusts stock levels inside an atomic IMMEDIATE transaction with Poka-Yoke lower-bound check (>= 0).
    Supports mode='delta' (relative +/- delta), 'add', 'deduct', or 'set' (exact stock).
    Logs valid updates to Live Audit Console and logs underflow traps to Defect Tracker & system_errors.log.
    """
    conn = None
    try:
        mode = str(mode or "delta").strip().lower()
        if mode not in ("delta", "add", "deduct", "set"):
            raise ValueError(f"Unsupported stock adjustment mode '{mode}'.")

        if mode in ("add", "deduct", "set"):
            if quantity is None or str(quantity).strip() == "":
                raise ValueError("Stock quantity must be a valid integer.")
            try:
                qty_val = int(quantity)
            except (ValueError, TypeError):
                raise ValueError("Stock quantity must be a valid integer.")
            if mode in ("add", "deduct") and qty_val <= 0:
                raise ValueError("Bulk adjustment quantity must be greater than 0.")
        else:
            try:
                delta = int(delta)
            except (ValueError, TypeError):
                raise ValueError("Delta adjustment must be a valid integer.")

        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        if user_id is not None:
            cursor.execute("SELECT quantity, name FROM items WHERE sku = ? AND user_id = ?", (sku, user_id))
        else:
            cursor.execute("SELECT quantity, name FROM items WHERE sku = ?", (sku,))
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return False, "Item not found."

        current_qty, item_name = row[0], row[1]

        if mode == "add":
            computed_delta = qty_val
            new_qty = current_qty + qty_val
        elif mode == "deduct":
            computed_delta = -qty_val
            new_qty = current_qty - qty_val
        elif mode == "set":
            new_qty = qty_val
            computed_delta = new_qty - current_qty
        else:
            computed_delta = delta
            new_qty = current_qty + delta

        if new_qty < 0:
            raise ValueError(
                f"Insufficient stock: cannot reduce below 0 for '{sku}' (Available: {current_qty}, Requested change: {computed_delta:+d})."
            )

        if user_id is not None:
            cursor.execute("UPDATE items SET quantity = ? WHERE sku = ? AND user_id = ?", (new_qty, sku, user_id))
        else:
            cursor.execute("UPDATE items SET quantity = ? WHERE sku = ?", (new_qty, sku))
        conn.commit()

        actor = actor_username or "System"
        log_audit_event(
            "StockUpdate",
            f"User '{actor}' updated SKU '{sku}' ({item_name}) [{mode}]: old={current_qty}, new={new_qty}, delta={computed_delta:+d}.",
        )
        return True, f"Stock updated ({current_qty} → {new_qty}, net {computed_delta:+d}). New Quantity: {new_qty}"
    except ValueError as ve:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        log_system_error("StockControl", str(ve))
        log_bug_to_db("StockModule", "NegativeStockAttempt", 3, str(ve))
        return False, str(ve)
    except Exception as e:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        log_system_error("StockControl", f"Update error: {e}")
        log_bug_to_db("StockModule", "UpdateFailure", 4, str(e))
        return False, str(e)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def update_item_details(
    sku: str,
    name: str,
    category: str,
    unit_price: str,
    reorder_level: str,
    user_id=None,
    supplier_name=None,
    quantity=None,
    actor_username: str = "",
):
    """Updates item attributes (and optional direct Stock Level) atomically with Poka-Yoke price/category audit logging."""
    conn = None
    try:
        name = str(name).strip()
        if not name or len(name) < 2:
            raise ValueError("Item name must be at least 2 characters long.")
        category = validate_category(category)
        price = validate_unit_price(unit_price)

        try:
            reorder = int(reorder_level)
        except ValueError:
            raise ValueError("Reorder level must be an integer.")
        if reorder < 0:
            raise ValueError("Reorder level cannot be negative.")

        parsed_qty = None
        if quantity is not None and str(quantity).strip() != "":
            try:
                parsed_qty = int(quantity)
            except (ValueError, TypeError):
                raise ValueError("Stock level must be a valid integer.")
            if parsed_qty < 0:
                raise ValueError(f"Insufficient stock: cannot reduce below 0 (Requested stock: {parsed_qty}).")

        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")

        if user_id is not None:
            cursor.execute(
                "SELECT quantity, unit_price, category FROM items WHERE sku = ? AND user_id = ?",
                (sku, user_id),
            )
        else:
            cursor.execute(
                "SELECT quantity, unit_price, category FROM items WHERE sku = ?",
                (sku,),
            )
        existing_row = cursor.fetchone()
        if not existing_row:
            conn.rollback()
            return False, f"Item with SKU '{sku}' not found."
        old_qty, old_price, old_cat = int(existing_row[0]), float(existing_row[1]), str(existing_row[2] or "")

        new_qty = parsed_qty if parsed_qty is not None else old_qty

        if supplier_name is not None:
            v_sup = str(supplier_name).strip()
            if user_id is not None:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, supplier_name = ?, quantity = ?
                    WHERE sku = ? AND user_id = ?
                    """,
                    (name, category, price, reorder, v_sup, new_qty, sku, user_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, supplier_name = ?, quantity = ?
                    WHERE sku = ?
                    """,
                    (name, category, price, reorder, v_sup, new_qty, sku),
                )
        else:
            if user_id is not None:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, quantity = ?
                    WHERE sku = ? AND user_id = ?
                    """,
                    (name, category, price, reorder, new_qty, sku, user_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, quantity = ?
                    WHERE sku = ?
                    """,
                    (name, category, price, reorder, new_qty, sku),
                )
        conn.commit()

        actor = actor_username or "System"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if round(price, 2) != round(old_price, 2):
            old_val = round(old_qty * old_price, 2)
            new_val = round(new_qty * price, 2)
            log_audit_event(
                "PriceAudit",
                f"User: '{actor}' | SKU: '{sku}' | Old Price: ₹{old_price:.2f} -> New Price: ₹{price:.2f} | "
                f"Asset Valuation: ₹{old_val:.2f} -> ₹{new_val:.2f} | Timestamp: {ts}",
            )

        if category != old_cat:
            log_audit_event(
                "CategoryAudit",
                f"User: '{actor}' | SKU: '{sku}' | Old Category: '{old_cat}' -> New Category: '{category}' | Timestamp: {ts}",
            )

        if parsed_qty is not None and new_qty != old_qty:
            delta = new_qty - old_qty
            log_audit_event(
                "BulkStockEdit",
                f"User '{actor}' edited SKU '{sku}' ({name}) stock via Edit Modal: old={old_qty}, new={new_qty}, delta={delta:+d}.",
            )
        return True, f"Item '{sku}' updated successfully."
    except ValueError as ve:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        log_system_error("Validation", str(ve))
        defect_type = "NegativeStockAttempt" if "cannot reduce below 0" in str(ve) else "ValidationFailure"
        severity = 3 if defect_type == "NegativeStockAttempt" else 2
        log_bug_to_db("ValidationModule", defect_type, severity, f"Failed update for SKU '{sku}': {ve}")
        return False, str(ve)
    except Exception as e:
        if conn:
            try:
                conn.rollback()
                conn.close()
                conn = None
            except Exception:
                pass
        log_system_error("InventoryLogic", f"Update item error: {e}")
        log_bug_to_db("InventoryCRUD", "UpdateFailure", 4, str(e))
        return False, str(e)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_all_categories(user_id=None):
    """Returns verified standard categories merged with distinct store categories."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute("SELECT DISTINCT category FROM items WHERE user_id = ? ORDER BY category ASC", (user_id,))
        else:
            cursor.execute("SELECT DISTINCT category FROM items ORDER BY category ASC")
        rows = cursor.fetchall()
        merged = list(STANDARD_CATEGORIES)
        seen = {c.lower() for c in merged}
        for r in rows:
            val = str(r[0] or "").strip()
            if val and val.lower() not in seen:
                merged.append(val)
                seen.add(val.lower())
        return merged
    except Exception:
        return list(STANDARD_CATEGORIES)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def get_inventory_statistics(user_id=None):
    """Computes high-level KPI metrics for the inventory dashboard, optionally filtered by user_id."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        query = """
            SELECT 
                COUNT(*) as total_skus,
                COALESCE(SUM(quantity), 0) as total_units,
                COALESCE(SUM(quantity * unit_price), 0.0) as total_valuation,
                COALESCE(SUM(CASE WHEN quantity <= reorder_level THEN 1 ELSE 0 END), 0) as low_stock_count,
                COALESCE(SUM(CASE WHEN quantity = 0 THEN 1 ELSE 0 END), 0) as out_of_stock_count
            FROM items
        """
        if user_id is not None:
            query += " WHERE user_id = ?"
            cursor.execute(query, (user_id,))
        else:
            cursor.execute(query)
        row = cursor.fetchone()
        return {
            "total_skus": row[0] or 0,
            "total_units": row[1] or 0,
            "total_valuation": float(row[2] or 0.0),
            "low_stock_count": row[3] or 0,
            "out_of_stock_count": row[4] or 0,
        }
    except Exception as e:
        log_system_error("InventoryLogic", f"Stats calculation error: {e}")
        return {
            "total_skus": 0,
            "total_units": 0,
            "total_valuation": 0.0,
            "low_stock_count": 0,
            "out_of_stock_count": 0,
        }
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
