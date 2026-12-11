import re
from app.database import get_connection
from app.bug_tracker import log_bug_to_db, log_system_error, log_audit_event


def validate_item_data(sku: str, name: str, category: str, quantity: str, unit_price: str, reorder_level: str = "5"):
    """
    Poka-Yoke Validation Layer (Q09 Target):
    Prevents bad data entry before interacting with SQLite.
    """
    sku = str(sku).strip()
    name = str(name).strip()
    category = str(category).strip()

    # 1. SKU Format Check: Pattern 'SKU-XXXX' (alphanumeric 3 to 8 chars)
    if not re.match(r"^SKU-[A-Z0-9]{3,8}$", sku):
        raise ValueError("Invalid SKU format. Must match pattern 'SKU-XXXX' (e.g., SKU-101, SKU-AB01).")

    # 2. Item Name & Category Validation
    if not name or len(name) < 2:
        raise ValueError("Item name must be at least 2 characters long.")
    if not category:
        raise ValueError("Category cannot be blank.")

    # 3. Numeric & Boundary Checks
    try:
        qty = int(quantity)
    except ValueError:
        raise ValueError("Quantity must be a valid integer.")

    if qty < 0:
        raise ValueError("Quantity cannot be negative (Poka-Yoke lower limit violation).")

    try:
        price = float(unit_price)
    except ValueError:
        raise ValueError("Unit price must be a valid number.")

    if price <= 0:
        raise ValueError("Unit price must be strictly greater than 0.")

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
            final_price = v_price if update_pricing else ex_price
            final_reorder = v_reorder if update_pricing else ex_reorder
            final_supplier = ex_sup if ex_sup else v_supplier

            cursor.execute(
                """
                UPDATE items
                SET quantity = ?, unit_price = ?, reorder_level = ?, supplier_name = ?
                WHERE item_id = ?
                """,
                (new_qty, final_price, final_reorder, final_supplier, ex_id),
            )
            conn.commit()

            actor = actor_username or "System"
            pricing_note = (
                f"price=₹{final_price:.2f}, reorder={final_reorder}"
                if update_pricing
                else "pricing unchanged"
            )
            log_audit_event(
                "StockMerge",
                f"Merged +{v_qty} units into '{ex_name}' ({ex_sku}) by '{actor}': "
                f"stock {ex_qty} -> {new_qty} ({pricing_note}).",
            )
            return {
                "success": True,
                "merged": True,
                "sku": ex_sku,
                "message": (
                    f"Stock merged into existing item '{ex_name}' ({ex_sku}): "
                    f"+{v_qty} units added (New Stock: {new_qty})."
                ),
                "item": {
                    "id": ex_id,
                    "sku": ex_sku,
                    "name": ex_name,
                    "category": ex_cat,
                    "quantity": new_qty,
                    "unit_price": final_price,
                    "reorder_level": final_reorder,
                    "total_value": round(new_qty * final_price, 2),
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


def update_stock(sku: str, delta: int, user_id=None):
    """Adjusts stock levels inside an atomic IMMEDIATE transaction with lower bound Poka-Yoke check."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")
        if user_id is not None:
            cursor.execute("SELECT quantity FROM items WHERE sku = ? AND user_id = ?", (sku, user_id))
        else:
            cursor.execute("SELECT quantity FROM items WHERE sku = ?", (sku,))
        row = cursor.fetchone()
        if not row:
            conn.rollback()
            return False, "Item not found."

        current_qty = row[0]
        new_qty = current_qty + delta
        if new_qty < 0:
            raise ValueError(f"Insufficient stock. Available: {current_qty}, Requested deduction: {abs(delta)}")

        if user_id is not None:
            cursor.execute("UPDATE items SET quantity = ? WHERE sku = ? AND user_id = ?", (new_qty, sku, user_id))
        else:
            cursor.execute("UPDATE items SET quantity = ? WHERE sku = ?", (new_qty, sku))
        conn.commit()
        return True, f"Stock updated. New Quantity: {new_qty}"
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


def update_item_details(sku: str, name: str, category: str, unit_price: str, reorder_level: str, user_id=None, supplier_name=None):
    """Updates non-stock attributes of an existing item atomically, scoped to user_id."""
    conn = None
    try:
        name = str(name).strip()
        category = str(category).strip()
        if not name or len(name) < 2:
            raise ValueError("Item name must be at least 2 characters long.")
        if not category:
            raise ValueError("Category cannot be blank.")

        try:
            price = float(unit_price)
        except ValueError:
            raise ValueError("Unit price must be a valid number.")
        if price <= 0:
            raise ValueError("Unit price must be strictly greater than 0.")

        try:
            reorder = int(reorder_level)
        except ValueError:
            raise ValueError("Reorder level must be an integer.")
        if reorder < 0:
            raise ValueError("Reorder level cannot be negative.")

        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE;")

        if supplier_name is not None:
            v_sup = str(supplier_name).strip()
            if user_id is not None:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, supplier_name = ?
                    WHERE sku = ? AND user_id = ?
                    """,
                    (name, category, price, reorder, v_sup, sku, user_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?, supplier_name = ?
                    WHERE sku = ?
                    """,
                    (name, category, price, reorder, v_sup, sku),
                )
        else:
            if user_id is not None:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?
                    WHERE sku = ? AND user_id = ?
                    """,
                    (name, category, price, reorder, sku, user_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE items
                    SET name = ?, category = ?, unit_price = ?, reorder_level = ?
                    WHERE sku = ?
                    """,
                    (name, category, price, reorder, sku),
                )
        conn.commit()
        if cursor.rowcount == 0:
            return False, f"Item with SKU '{sku}' not found."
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
        log_bug_to_db("ValidationModule", "ValidationFailure", 2, f"Failed update for SKU '{sku}': {ve}")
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
    """Returns list of distinct categories present in inventory for user_id."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if user_id is not None:
            cursor.execute("SELECT DISTINCT category FROM items WHERE user_id = ? ORDER BY category ASC", (user_id,))
        else:
            cursor.execute("SELECT DISTINCT category FROM items ORDER BY category ASC")
        rows = cursor.fetchall()
        distinct = [r[0] for r in rows if r[0]]
        return distinct if distinct else ["Peripherals", "Display", "Electronics", "Accessories"]
    except Exception:
        return ["Peripherals", "Display", "Electronics", "Accessories"]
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
