import re
import sqlite3
from werkzeug.security import generate_password_hash, check_password_hash
from app.database import get_connection, VALID_ROLES, DEFAULT_ROLE


def validate_password_complexity(password: str) -> tuple[bool, str]:
    """
    Validates strict password complexity:
    - Must contain at least one uppercase letter (A-Z)
    - Must contain at least one numeric digit (0-9)
    - Must contain at least one special character (e.g. @$!%*?&#)
    Returns (True, "") or (False, "Password must include at least one uppercase letter, one number, and one special character.")
    """
    if not password:
        return False, "Password cannot be empty."
    if not re.search(r'[A-Z]', password):
        return False, "Password must include at least one uppercase letter, one number, and one special character."
    if not re.search(r'[0-9]', password):
        return False, "Password must include at least one uppercase letter, one number, and one special character."
    if not re.search(r'[^A-Za-z0-9]', password):
        return False, "Password must include at least one uppercase letter, one number, and one special character."
    return True, ""


def _enrich_user_dict(cursor, row):
    """Builds user profile dict including tenant_id and linked Customer/Vendor context."""
    u_id, u_name, s_name, s_owner, role, is_active, created_by, created_at = row
    effective_role = role or DEFAULT_ROLE
    tenant_id = created_by if created_by is not None else u_id
    if created_by is None and effective_role != DEFAULT_ROLE and (s_name or "").strip():
        cursor.execute(
            """
            SELECT id FROM users
            WHERE role = 'Store Administrator' AND LOWER(TRIM(store_name)) = LOWER(TRIM(?))
            ORDER BY id ASC LIMIT 1
            """,
            (s_name,),
        )
        parent_row = cursor.fetchone()
        if parent_row:
            tenant_id = parent_row[0]

    user_dict = {
        "id": u_id,
        "username": u_name,
        "store_name": s_name or "",
        "store_owner_name": s_owner or "",
        "role": effective_role,
        "is_active": is_active,
        "created_by": created_by if created_by is not None else (tenant_id if effective_role != DEFAULT_ROLE and tenant_id != u_id else None),
        "tenant_id": tenant_id,
        "store_owner_id": tenant_id,
        "created_at": created_at,
    }

    if user_dict["role"] == "B2B Customer":
        cursor.execute(
            """
            SELECT customer_id, name, company_name, credit_limit, outstanding_balance
            FROM customers
            WHERE login_user_id = ?
               OR (LOWER(TRIM(name)) = LOWER(TRIM(?)) AND ? != '')
            ORDER BY (login_user_id = ?) DESC
            LIMIT 1
            """,
            (u_id, s_owner or "", (s_owner or "").strip(), u_id),
        )
        crow = cursor.fetchone()
        if crow:
            user_dict["customer_id"] = crow[0]
            user_dict["customer_name"] = crow[1]
            user_dict["company_name"] = crow[2] or ""
            user_dict["credit_limit"] = float(crow[3] or 0.0)
            user_dict["outstanding_balance"] = float(crow[4] or 0.0)
    elif user_dict["role"] == "Supplier":
        cursor.execute(
            """
            SELECT vendor_id, vendor_name, contact_person, supplied_categories
            FROM vendors
            WHERE login_user_id = ?
               OR (LOWER(TRIM(vendor_name)) = LOWER(TRIM(?)) AND ? != '')
            ORDER BY (login_user_id = ?) DESC
            LIMIT 1
            """,
            (u_id, s_owner or "", (s_owner or "").strip(), u_id),
        )
        vrow = cursor.fetchone()
        if vrow:
            user_dict["vendor_id"] = vrow[0]
            user_dict["vendor_name"] = vrow[1]
            user_dict["contact_person"] = vrow[2] or ""
            user_dict["supplied_categories"] = vrow[3] or ""

    return user_dict


def register_user(username: str, password: str, store_name: str = "", store_owner_name: str = "", role: str = DEFAULT_ROLE, created_by: int = None):
    """
    Registers a new user in the SQLite database with a hashed password and role.
    Returns (True, user_dict) on success, or (False, error_message).
    """
    username = str(username).strip()
    password = str(password).strip()
    store_name = str(store_name).strip()
    store_owner_name = str(store_owner_name).strip()
    role = str(role).strip() if role else DEFAULT_ROLE

    if role not in VALID_ROLES:
        return False, f"Invalid role '{role}'. Allowed roles: {', '.join(VALID_ROLES)}."

    if len(username) < 3:
        return False, "Username must be at least 3 characters long."
    if len(username) > 13:
        return False, "Username must not exceed 13 characters."

    pw_ok, pw_err = validate_password_complexity(password)
    if not pw_ok:
        return False, pw_err

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,))
        if cursor.fetchone():
            return False, f"Username '{username}' is already registered. Please choose another."

        password_hash = generate_password_hash(password)
        cursor.execute(
            """
            INSERT INTO users (username, password_hash, store_name, store_owner_name, role, is_active, created_by)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (username, password_hash, store_name, store_owner_name, role, created_by),
        )
        conn.commit()
        user_id = cursor.lastrowid
        tenant_id = created_by if created_by is not None else user_id

        return True, {
            "id": user_id,
            "username": username,
            "store_name": store_name,
            "store_owner_name": store_owner_name,
            "role": role,
            "is_active": 1,
            "created_by": created_by,
            "tenant_id": tenant_id,
            "store_owner_id": tenant_id,
        }
    except Exception as e:
        return False, f"Failed to register user: {e}"
    finally:
        if conn:
            conn.close()


def authenticate_user(username: str, password: str):
    """
    Authenticates a user by checking the password hash and active status in SQLite.
    Returns (True, user_dict) on success, or (False, error_message).
    """
    username = str(username).strip()
    password = str(password).strip()

    if not username or not password:
        return False, "Please enter both username and password."

    if len(username) > 13:
        return False, "Username must not exceed 13 characters."

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, username, password_hash, store_name, store_owner_name, role, is_active, created_by, created_at
            FROM users WHERE username = ? COLLATE NOCASE
            """,
            (username,),
        )
        row = cursor.fetchone()
        if not row:
            return False, "Invalid username or password."

        u_id, u_name, u_hash, s_name, s_owner, role, is_active, created_by, created_at = row
        if not check_password_hash(u_hash, password):
            return False, "Invalid username or password."

        if is_active == 0:
            return False, "Account has been deactivated. Please contact your Store Administrator."

        enriched = _enrich_user_dict(
            cursor, (u_id, u_name, s_name, s_owner, role, is_active, created_by, created_at)
        )
        return True, enriched
    except Exception as e:
        return False, f"Authentication error: {e}"
    finally:
        if conn:
            conn.close()


def get_user_profile(username: str):
    """Retrieves full profile, tenant mapping, and store configuration for a username."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, username, store_name, store_owner_name, role, is_active, created_by, created_at
            FROM users WHERE username = ? COLLATE NOCASE
            """,
            (username.strip(),),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return _enrich_user_dict(cursor, row)
    finally:
        if conn:
            conn.close()


def get_user_profile_by_id(user_id: int):
    """Retrieves profile by user ID."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, username, store_name, store_owner_name, role, is_active, created_by, created_at
            FROM users WHERE id = ?
            """,
            (user_id,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return _enrich_user_dict(cursor, row)
    finally:
        if conn:
            conn.close()


def update_store_settings(username: str, store_name: str, store_owner_name: str):
    """Updates the store name and store owner name for a user."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE users
            SET store_name = ?, store_owner_name = ?
            WHERE username = ? COLLATE NOCASE
            """,
            (store_name.strip(), store_owner_name.strip(), username.strip()),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return False, "User account not found."
        return True, "Store settings saved successfully."
    except Exception as e:
        return False, f"Failed to update store settings: {e}"
    finally:
        if conn:
            conn.close()


def delete_user_account(username: str, password: str):
    """
    Deletes the user account permanently after verifying the password confirmation.
    Returns (True, message) on success or (False, error_message).
    """
    username = str(username).strip()
    password = str(password).strip()

    if not password:
        return False, "Password confirmation is required to delete your account."

    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, password_hash FROM users WHERE username = ? COLLATE NOCASE",
            (username,),
        )
        row = cursor.fetchone()
        if not row:
            return False, "User account not found."

        u_id, u_hash = row
        if not check_password_hash(u_hash, password):
            return False, "Incorrect password. Account deletion canceled."

        cursor.execute("DELETE FROM users WHERE id = ?", (u_id,))
        conn.commit()
        return True, "Account permanently deleted."
    except Exception as e:
        return False, f"Account deletion failed: {e}"
    finally:
        if conn:
            conn.close()


# =============================================================================
# STAFF & PARTNER MANAGEMENT FUNCTIONS (STORE ADMINISTRATOR ROLE ONLY)
# =============================================================================

def create_staff_user(admin_user_id: int, username: str, password: str, role: str, entity_name: str = ""):
    """
    Creates a new staff or partner credential linked to the administrator's store.
    Also creates linked `customers` or `vendors` profile for external portal roles.
    """
    admin_profile = get_user_profile_by_id(admin_user_id)
    if not admin_profile:
        return False, "Store Administrator not found."
    if admin_profile["role"] != "Store Administrator":
        return False, "Only a Store Administrator can create staff or partner credentials."

    if role not in VALID_ROLES:
        return False, f"Invalid role '{role}'."

    display_owner = entity_name.strip() if entity_name.strip() else admin_profile["store_owner_name"]
    ok, result = register_user(
        username=username,
        password=password,
        store_name=admin_profile["store_name"],
        store_owner_name=display_owner,
        role=role,
        created_by=admin_user_id,
    )
    if not ok:
        return False, result

    # Auto-link customer/vendor record if external role
    if role in ("B2B Customer", "Supplier"):
        conn = None
        try:
            conn = get_connection()
            cursor = conn.cursor()
            if role == "B2B Customer":
                c_name = entity_name.strip() or username.strip()
                cursor.execute(
                    """
                    INSERT INTO customers (user_id, login_user_id, name, company_name)
                    VALUES (?, ?, ?, ?)
                    """,
                    (admin_user_id, result["id"], c_name, c_name),
                )
                result["customer_id"] = cursor.lastrowid
                result["customer_name"] = c_name
            elif role == "Supplier":
                v_name = entity_name.strip() or username.strip()
                cursor.execute(
                    """
                    INSERT INTO vendors (user_id, login_user_id, vendor_name, contact_person)
                    VALUES (?, ?, ?, ?)
                    """,
                    (admin_user_id, result["id"], v_name, username.strip()),
                )
                result["vendor_id"] = cursor.lastrowid
                result["vendor_name"] = v_name
            conn.commit()
        except Exception:
            pass
        finally:
            if conn:
                conn.close()

    return True, result


def list_staff_users(admin_user_id: int):
    """Lists all staff and partner accounts created by this administrator."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, username, role, is_active, created_at, store_owner_name
            FROM users
            WHERE created_by = ?
            ORDER BY id DESC
            """,
            (admin_user_id,),
        )
        rows = cursor.fetchall()
        staff = []
        for r in rows:
            staff.append({
                "id": r[0],
                "username": r[1],
                "role": r[2],
                "is_active": bool(r[3]),
                "created_at": r[4],
                "entity_name": r[5] or "",
            })
        return staff
    finally:
        if conn:
            conn.close()


def toggle_staff_status(admin_user_id: int, staff_id: int):
    """Toggles active/deactive status for a staff account created by this admin."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, is_active, username FROM users WHERE id = ? AND created_by = ?", (staff_id, admin_user_id))
        row = cursor.fetchone()
        if not row:
            return False, "Staff account not found or access denied."

        current_active = row[1]
        new_active = 0 if current_active == 1 else 1
        cursor.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_active, staff_id))
        conn.commit()

        status_label = "activated" if new_active == 1 else "deactivated"
        return True, f"Account '{row[2]}' has been {status_label}."
    except Exception as e:
        return False, f"Failed to update staff status: {e}"
    finally:
        if conn:
            conn.close()


def delete_staff_user(admin_user_id: int, staff_id: int):
    """Revokes and permanently deletes a staff account created by this admin."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, username FROM users WHERE id = ? AND created_by = ?", (staff_id, admin_user_id))
        row = cursor.fetchone()
        if not row:
            return False, "Staff account not found or access denied."

        cursor.execute("DELETE FROM users WHERE id = ? AND created_by = ?", (staff_id, admin_user_id))
        conn.commit()
        return True, f"Account '{row[1]}' permanently deleted."
    except Exception as e:
        return False, f"Failed to delete staff account: {e}"
    finally:
        if conn:
            conn.close()
