from pathlib import Path
from fastapi import FastAPI, Depends, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from decimal import Decimal, ROUND_HALF_UP
from fastapi import Response
from fastapi.responses import RedirectResponse
from fastapi import File, UploadFile
from pydantic import BaseModel, Field
import os
import json
import time
import urllib.request
from datetime import datetime, timezone, timedelta, date

from database import get_db
from schemas import UserSignup, UserSignin, CheckoutRequest, SupportCreate, SupportReply, OrderStatusUpdate, PaymentStatusUpdate, BookUpdate, BookCreate, PasswordResetSupportRequest, PasswordResetRequest, AdminPasswordReset, SaleEventCreate, SaleEventUpdate
from security import hash_password, verify_password, create_access_token, verify_token, COOKIE_NAME, COOKIE_SECURE
import mysql.connector

DISCOUNT_RATE_MAP = {
    10: Decimal("0.90"),
    15: Decimal("0.85"),
    20: Decimal("0.80"),
    25: Decimal("0.75"),
    30: Decimal("0.70"),
    50: Decimal("0.50"),
}
 
BASE_DIR = Path(__file__).resolve().parent
MAX_PFP_SIZE = 16 * 1024 * 1024
EXCHANGE_RATE_CACHE = {
    "rate": 4100.0,
    "updated_at": None,
    "fetched_at_ts": 0.0,
}
EXCHANGE_RATE_TTL_SECONDS = 6 * 60 * 60  # Refresh every 6 hours

app = FastAPI(title="Mini Book Shop API") 

# Mount static assets (CSS/JS/images) and initialize Jinja2 templates
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def detect_image_media_type(data: bytes, fallback: str = "image/png") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if fallback.startswith("image/"):
        return fallback
    return "image/png"

def get_current_user(request: Request, db=Depends(get_db)) -> dict:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    user_id = verify_token(token)
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT user_id, user_type_id, user_name, email FROM users WHERE user_id = %s AND status = 1",
            (user_id,),
        )
        user = cursor.fetchone()
    finally:
        cursor.close()

    if not user:
        raise HTTPException(status_code=401, detail="Account inactive or not found")
    return user

def require_admin(current_user: dict = Depends(get_current_user)) -> dict:
    if current_user.get("user_type_id") != 2:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user

def require_staff(current_user: dict = Depends(get_current_user)) -> dict:
    if current_user.get("user_type_id") not in (2, 3):
        raise HTTPException(status_code=403, detail="Cashier or admin access required")
    return current_user

# Sale dates follow Cambodia time (UTC+7)
SALE_TZ = timezone(timedelta(hours=7))

def get_db_now(db) -> datetime:
    """Current time from the database clock, in SALE_TZ."""
    cursor = db.cursor(dictionary=True)
    try:
        # UTC_TIMESTAMP ignores the MySQL session time zone setting
        cursor.execute("SELECT UTC_TIMESTAMP(3) AS utc_now")
        utc_now = cursor.fetchone()["utc_now"]
    finally:
        cursor.close()
    return utc_now.replace(tzinfo=timezone.utc).astimezone(SALE_TZ)

def sync_sale_events_by_python_date(db) -> dict:
    """
    Date check using the database clock:
    - Applies event discounts when start_date <= today < end_date.
    - Reverts product prices back to original_price once today >= end_date
      (the sale ends at 00:00 on end_date).
    - Sets @python_sale_gate = 1 so trg_product_update records the change.
    """
    today = get_db_now(db).date()
    cursor = db.cursor(dictionary=True)
    applied_count = 0
    reverted_count = 0

    try:
        cursor.execute("SET @python_sale_gate = 1")

        # 1. Revert expired events (today >= end_date)
        cursor.execute(
            """
            SELECT
                epd.sale_event_id,
                epd.product_id,
                epd.original_price,
                se.sale_type,
                se.end_date
            FROM event_product_discounts epd
            INNER JOIN sale_events se ON se.sale_event_id = epd.sale_event_id
            WHERE se.end_date <= %s
              AND epd.is_applied = 1
              AND epd.is_reverted = 0
              AND epd.original_price IS NOT NULL
            """,
            (today,),
        )
        expired_rows = cursor.fetchall()
        cursor.execute("SET @sale_update_reason = 'event_ended_revert'")

        for row in expired_rows:
            orig_price = Decimal(str(row["original_price"])).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            cursor.execute(
                """
                UPDATE products
                SET price = %s,
                    sale_event_id = NULL
                WHERE product_id = %s
                """,
                (orig_price, row["product_id"]),
            )
            cursor.execute(
                """
                UPDATE event_product_discounts
                SET is_reverted = 1
                WHERE sale_event_id = %s
                  AND product_id = %s
                """,
                (row["sale_event_id"], row["product_id"]),
            )
            reverted_count += 1

        # 2. Apply active events (start_date <= today < end_date)
        cursor.execute(
            """
            SELECT
                epd.sale_event_id,
                epd.product_id,
                epd.multiplier,
                epd.original_price,
                se.sale_type,
                se.end_date,
                p.price AS current_price
            FROM event_product_discounts epd
            INNER JOIN sale_events se ON se.sale_event_id = epd.sale_event_id
            INNER JOIN products p ON p.product_id = epd.product_id
            WHERE se.start_date <= %s
              AND se.end_date > %s
              AND epd.is_applied = 0
            """,
            (today, today),
        )
        active_rows = cursor.fetchall()
        cursor.execute("SET @sale_update_reason = 'event_started_apply'")

        for row in active_rows:
            base_price = Decimal(str(row["current_price"])).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            rate = Decimal(str(row["multiplier"]))
            discounted_price = (base_price * rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

            cursor.execute(
                """
                UPDATE event_product_discounts
                SET original_price = %s, is_applied = 1, is_reverted = 0
                WHERE sale_event_id = %s
                  AND product_id = %s
                """,
                (base_price, row["sale_event_id"], row["product_id"]),
            )
            cursor.execute(
                """
                UPDATE products
                SET price = %s,
                    sale_event_id = %s
                WHERE product_id = %s
                """,
                (
                    discounted_price,
                    row["sale_event_id"],
                    row["product_id"],
                ),
            )
            applied_count += 1

        cursor.execute("SET @python_sale_gate = 0")
        cursor.execute("SET @sale_update_reason = NULL")
        db.commit()
        return {"date": today.isoformat(), "applied": applied_count, "reverted": reverted_count}
    except Exception:
        db.rollback()
        raise
    finally:
        cursor.close()

# --- HTML Page Routes ---
@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(request, "home.html", {})

@app.get("/about")
def about_page(request: Request):
    return templates.TemplateResponse(request, "about.html", {})

@app.get("/sale")
def sale(request: Request):
    return templates.TemplateResponse(request, "sale.html", {})

@app.get("/contact")
def contact(request: Request):
    return templates.TemplateResponse(request, "contact.html", {})

@app.get("/checkout")
def checkout_page(request: Request):
    return templates.TemplateResponse(request, "checkout.html", {})

@app.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request, "signin.html", {})

@app.get("/signup_page")
def signup_page(request: Request):
    return templates.TemplateResponse(request, "signup.html", {})

@app.get("/user_dashboard")
def user_dashboard(request: Request):
    return templates.TemplateResponse(request, "home.html", {})

@app.get("/account")
def account_page(request: Request):
    return templates.TemplateResponse(request, "account.html", {})

def get_optional_user(request: Request, db=Depends(get_db)) -> dict | None:
    try:
        return get_current_user(request, db)
    except HTTPException:
        return None

@app.get("/admin_dashboard")
@app.get("/admin")
def admin_dashboard(request: Request, current_user: dict | None = Depends(get_optional_user)):
    if not current_user:
        return RedirectResponse("/login", status_code=303)
    if current_user["user_type_id"] != 2:
        return RedirectResponse("/user_dashboard", status_code=303)
    return templates.TemplateResponse(request, "admin.html", {"user": current_user})

@app.get("/cashier_dashboard")
@app.get("/cashier")
def cashier_dashboard(request: Request, current_user: dict | None = Depends(get_optional_user)):
    if not current_user:
        return RedirectResponse("/login", status_code=303)
    if current_user["user_type_id"] not in (2, 3):
        return RedirectResponse("/user_dashboard", status_code=303)
    return templates.TemplateResponse(request, "cashier.html", {"user": current_user})

@app.get("/reset-password")
def about(request: Request):
    return templates.TemplateResponse(request, "reset_password.html", {})

# --- API Endpoints ---
@app.get("/api/books")
def search_books(
    q: str = Query(default="", description="Search by title or author"),
    db=Depends(get_db),
):
    sync_sale_events_by_python_date(db)
    cursor = db.cursor(dictionary=True)
    try:
        if q.strip():
            search_term = f"%{q.strip()}%"
            cursor.execute(
                "SELECT product_id, product_name, author, price, stock_quantity, image_url, release_year, synopsis FROM products WHERE product_name LIKE %s OR author LIKE %s",
                (search_term, search_term),
            )
        else:
            cursor.execute("SELECT product_id, product_name, price, stock_quantity, author, image_url, release_year, synopsis, type_name, description FROM vw_product_detail")
        return {"books": cursor.fetchall()}
    finally:
        cursor.close()

@app.get("/api/books/best-selling")
def get_best_selling_books(db=Depends(get_db)):
    sync_sale_events_by_python_date(db)
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT
                product_id,
                product_name,
                type_name,
                total_qty_sold,
                times_ordered,
                author,
                price,
                stock_quantity,
                image_url,
                release_year,
                synopsis,
                description
            FROM vw_best_selling_books
        """)
        return {"books": cursor.fetchall()}
    finally:
        cursor.close()

@app.post("/api/signup", status_code=201)
def signup(user: UserSignup, db=Depends(get_db)):
    if not user.agreed:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "You must agree to the terms."},
        )

    cursor = db.cursor(dictionary=True)
    try:
        # Check if username or email already exists
        cursor.execute(
            "SELECT user_id FROM users WHERE email = %s OR user_name = %s",
            (user.email, user.username),
        )
        if cursor.fetchone():
            raise HTTPException(
                status_code=400,
                detail="Username or email already registered",
            )

        # Look up 'customer' user_type_id by default
        cursor.execute(
            "SELECT user_type_id FROM user_types WHERE type_name = %s",
            ("customer",),
        )
        type_result = cursor.fetchone()
        if not type_result:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "message": "Default 'customer' user type not found in database.",
                },
            )

        customer_type_id = type_result["user_type_id"]
        hashed_pw = hash_password(user.password)

        insert_query = """
            INSERT INTO users (user_type_id, user_name, email, password, create_date, status)
            VALUES (%s, %s, %s, %s, NOW(), 1)
        """
        cursor.execute(
            insert_query,
            (customer_type_id, user.username, user.email, hashed_pw),
        )
        db.commit()

        return {
            "status": "success",
            "message": "Account created successfully!",
            "user_id": cursor.lastrowid,
            "redirect": "/login",
        }

    except mysql.connector.Error as err:
        db.rollback()
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": f"Database error: {err.msg}"},
        )

@app.post("/api/signin")
def signin(credentials: UserSignin, response: Response, db=Depends(get_db)):
    if not credentials.agreed:
        raise HTTPException(status_code=400, detail="Please agree to the Terms and conditions.")

    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT user_id, user_type_id, user_name, email, password FROM users WHERE user_name = %s OR email = %s",
            (credentials.username, credentials.email),
        )
        user = cursor.fetchone()
    finally:
        cursor.close()

    stored_pw = user["password"] if user else ""
    is_valid = (
        verify_password(credentials.password, stored_pw)
        if stored_pw.startswith("$2")
        else credentials.password == stored_pw
    )

    if not user or not is_valid:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    
    # Store only the user id in token/ look up user_type_id live from database
    token = create_access_token({"sub": str(user["user_id"])})
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=60 * 60 *24,
        path="/"
    )
    # Route users by their database user_type_id (1=customer, 2=admin, 3=cashier)
    role_redirects = {1: "/user_dashboard", 2: "/admin_dashboard", 3: "/cashier_dashboard"}
    return {
        "message": "Login successful!",
        "redirect": role_redirects.get(user["user_type_id"], "/user_dashboard"),
        "token_type": "bearer",
        "user": {
            "user_id": user["user_id"],
            "user_type_id": user["user_type_id"],
            "user_name": user["user_name"],
            "email": user["email"],
        },
    }

@app.get("/api/account")
def get_account_data(current_user: dict = Depends(get_current_user), db=Depends(get_db)):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT
                user_id,
                user_type_id,
                user_name,
                email,
                create_date,
                (profile_picture IS NOT NULL AND OCTET_LENGTH(profile_picture) > 0) AS has_profile_picture
            FROM users
            WHERE user_id = %s
            """,
            (current_user["user_id"],),
        )
        user_row = cursor.fetchone()
        if not user_row:
            raise HTTPException(status_code=404, detail="User not found")

        cursor.execute(
            """
            SELECT order_id, order_date, order_status, total_price
            FROM orders
            WHERE user_id = %s
            ORDER BY order_id DESC
            """,
            (current_user["user_id"],),
        )
        orders = cursor.fetchall()

        order_ids = [o["order_id"] for o in orders]
        items_by_order = {oid: [] for oid in order_ids}
        if order_ids:
            placeholders = ", ".join(["%s"] * len(order_ids))
            cursor.execute(
                f"""
                SELECT order_id, product_name, quantity, sub_total
                FROM vw_order_tracking
                WHERE order_id IN ({placeholders})
                """,
                tuple(order_ids),
            )
            for detail in cursor.fetchall():
                items_by_order[detail["order_id"]].append(detail)

        for o in orders:
            o["items"] = items_by_order.get(o["order_id"], [])

        cursor.execute(
            """
            SELECT
                support_id,
                support_email,
                support_message,
                message AS reply
            FROM support
            WHERE LOWER(support_email) = LOWER(%s)
              AND message IS NOT NULL
              AND TRIM(message) <> ''
            ORDER BY support_id DESC
            """,
            (user_row["email"],),
        )
        support_replies = cursor.fetchall()

        return {
            "user": {
                "user_id": user_row["user_id"],
                "user_type_id": user_row["user_type_id"],
                "user_name": user_row["user_name"],
                "email": user_row["email"],
                "create_date": user_row["create_date"].isoformat() if user_row["create_date"] else None,
                "has_profile_picture": bool(user_row["has_profile_picture"]),
            },
            "orders": [
                {
                    "order_id": o["order_id"],
                    "order_date": o["order_date"].isoformat() if o["order_date"] else None,
                    "order_status": o["order_status"] or "Pending",
                    "total_price": float(o["total_price"]) if o["total_price"] is not None else 0.0,
                    "items": o["items"],
                }
                for o in orders
            ],
            "support_replies": support_replies,
        }
    finally:
        cursor.close()


@app.post("/api/account/pfp")
async def upload_profile_picture(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are allowed")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > MAX_PFP_SIZE:
        raise HTTPException(status_code=413, detail="Profile picture must be 16 MB or less")

    cursor = db.cursor()
    try:
        cursor.execute(
            "UPDATE users SET profile_picture = %s WHERE user_id = %s",
            (content, current_user["user_id"]),
        )
        db.commit()
        return {"message": "Profile picture updated", "size_bytes": len(content)}
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


@app.get("/api/account/pfp/{user_id}")
def get_profile_picture(user_id: int, db=Depends(get_db)):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT profile_picture FROM users WHERE user_id = %s",
            (user_id,),
        )
        row = cursor.fetchone()
    finally:
        cursor.close()

    if not row or not row.get("profile_picture"):
        raise HTTPException(status_code=404, detail="No profile picture found")

    raw_bytes = bytes(row["profile_picture"])
    media_type = detect_image_media_type(raw_bytes)
    return Response(
        content=raw_bytes,
        media_type=media_type,
        headers={"Cache-Control": "no-store, max-age=0"},
    )

@app.get("/api/me")
def get_me(current_user: dict = Depends(get_current_user)):
    return {"user": current_user}
    
@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"message": "Logged out", "redirect": "/login"}

@app.post("/api/checkout")
def checkout(order: CheckoutRequest, current_user: dict = Depends(get_current_user), db=Depends(get_db)):
    if not order.items:
        raise HTTPException(status_code=400, detail="Cart is empty")
    # Revert ended sales first, so nobody pays an expired price
    sync_sale_events_by_python_date(db)
    cursor = db.cursor(dictionary=True)
    try:
        if not getattr(db, "in_transaction", False):
            db.start_transaction()
        total_amount = 0.0
        verified_items = []

        # Lock and verify products + stock
        for item in order.items:
            cursor.execute(
                """
                SELECT product_id, product_name, price, stock_quantity
                FROM products
                WHERE product_id = %s
                FOR UPDATE
                """,
                (item.product_id,),
            )
            book = cursor.fetchone()

            if not book:
                raise HTTPException(
                    status_code=404,
                    detail=f"Product ID {item.product_id} not found",
                )
            if int(book["stock_quantity"] or 0) < item.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f"Not enough stock for '{book['product_name']}'",
                )

            unit_price = float(book["price"])
            subtotal = round(unit_price * item.quantity, 2)
            total_amount = round(total_amount + subtotal, 2)
            verified_items.append(
                (book["product_id"], item.quantity, subtotal)
            )
        # Require a signed-in user_id and ensure it exists in users
        resolved_user_id = current_user["user_id"]
        if not resolved_user_id:
            raise HTTPException(status_code=401, detail="Please sign in first.")

        cursor.execute(
            "SELECT user_id FROM users WHERE user_id = %s",
            (resolved_user_id,),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=400, detail="Invalid user_id")

        # Insert into orders
        cursor.execute(
            """
            INSERT INTO orders (user_id, order_date, order_status, total_price)
            VALUES (%s, NOW(), %s, %s)
            """,
            (resolved_user_id, "Pending", round(total_amount, 2)),
        )
        order_id = cursor.lastrowid

        first_order_detail_id = None

        # Insert into order_details and update products.stock_quantity
        for product_id, quantity, subtotal in verified_items:
            cursor.execute(
                """
                INSERT INTO order_details (orders_order_id, quantity, sub_total, product_id)
                VALUES (%s, %s, %s, %s)
                """,
                (order_id, quantity, subtotal, product_id),
            )
            if first_order_detail_id is None:
                first_order_detail_id = cursor.lastrowid

            cursor.execute(
                """
                UPDATE products
                SET stock_quantity = stock_quantity - %s
                WHERE product_id = %s
                """,
                (quantity, product_id),
            )

        # Determine payment status based on payment method
        payment_method = (order.payment_method or "").strip()

        if payment_method == "Cash on Delivery":
            resolved_payment_status = "Pending"

        elif payment_method in ("KHQR / Bank Transfer", "Card"):
            resolved_payment_status = "Paid"

        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid payment method"
            )

        # Insert payment record linked to order_details
        if first_order_detail_id is not None:
            cursor.execute(
                """
                INSERT INTO payments (
                    payment_method, payment_date, paymentstatus, order_details_order_detail_id
                )
                VALUES (%s, NOW(), %s, %s)
                """,
                (order.payment_method, resolved_payment_status, first_order_detail_id),
            )

        db.commit()
        return {
            "message": "Checkout successful",
            "order": {
                "order_id": order_id,
                "total": total_amount,
                "payment_method": order.payment_method,
            },
        }

    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cursor.close()


@app.post("/api/support")
def create_support_message(
    payload: SupportCreate,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    msg_text = payload.message.strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    # Use the authenticated user's email by default
    sender_email = (payload.email or current_user.get("email") or "").strip()
    if not sender_email:
        raise HTTPException(status_code=400, detail="Email is required")

    cursor = db.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO support (support_email, support_message)
            VALUES (%s, %s)
            """,
            (sender_email, msg_text),
        )
        db.commit()
        return {
            "status": "success",
            "message": "Your message has been sent to support!",
            "support_id": cursor.lastrowid,
        }

    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cursor.close()

@app.get("/api/admin/support")
def get_all_support_messages(
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT
                support_id,
                support_email,
                support_message,
                message AS reply
            FROM support
            ORDER BY support_id DESC
            """
        )
        rows = cursor.fetchall()
        return {
            "messages": [
                {
                    "support_id": r["support_id"],
                    "support_email": r["support_email"],
                    "support_message": r["support_message"],
                    "reply": r["reply"] or "",
                }
                for r in rows
            ]
        }
    finally:
        cursor.close()


@app.post("/api/admin/support/{support_id}/reply")
def reply_to_support_message(
    support_id: int,
    payload: SupportReply,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    reply_text = payload.reply.strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply cannot be empty")

    cursor = db.cursor()
    try:
        cursor.execute(
            """
            UPDATE support
            SET message = %s
            WHERE support_id = %s
            """,
            (reply_text, support_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Support message not found")
        db.commit()
        return {
            "status": "success",
            "support_id": support_id,
            "reply": reply_text,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


@app.post("/api/book", status_code=201)
def create_book(
    book: BookCreate,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT product_type_id FROM product_types WHERE product_type_id = %s",
            (book.product_type_id,),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=400, detail="Invalid product_type_id")

        price_val = book.price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cost_val = book.cost_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        cursor.execute(
            """
            INSERT INTO products (
                product_name,
                author,
                release_year,
                synopsis,
                price,
                cost_price,
                stock_quantity,
                image_url,
                status,
                product_type_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                book.product_name.strip(),
                book.author.strip(),
                book.release_year,
                book.synopsis.strip(),
                price_val,
                cost_val,
                book.stock_quantity,
                book.image_url.strip(),
                book.status,
                book.product_type_id,
            ),
        )
        db.commit()
        new_id = cursor.lastrowid
        return {
            "status": "success",
            "message": "Book added to catalog!",
            "product_id": new_id,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()

@app.get("/api/admin/orders")
def get_all_admin_orders(
    _staff: dict = Depends(require_staff),
    db=Depends(get_db),
):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT
                o.order_id,
                o.user_id,
                u.user_name,
                u.email,
                o.order_date,
                o.order_status,
                o.total_price,
                COALESCE(MAX(p.paymentstatus), 'Pending') AS payment_status
            FROM orders o
            LEFT JOIN users u ON u.user_id = o.user_id
            LEFT JOIN order_details od ON od.orders_order_id = o.order_id
            LEFT JOIN payments p ON p.order_details_order_detail_id = od.order_detail_id
            GROUP BY
                o.order_id,
                o.user_id,
                u.user_name,
                u.email,
                o.order_date,
                o.order_status,
                o.total_price
            ORDER BY o.order_id DESC
            """
        )
        orders = cursor.fetchall()

        order_ids = [o["order_id"] for o in orders]
        items_by_order = {oid: [] for oid in order_ids}
        if order_ids:
            placeholders = ", ".join(["%s"] * len(order_ids))
            cursor.execute(
                f"""
                SELECT order_id, product_name, quantity, sub_total
                FROM vw_order_tracking
                WHERE order_id IN ({placeholders})
                """,
                tuple(order_ids),
            )
            for row in cursor.fetchall():
                items_by_order[row["order_id"]].append(row)

        return {
            "orders": [
                {
                    "order_id": o["order_id"],
                    "user_id": o["user_id"],
                    "user_name": o["user_name"] or "Guest / Unknown",
                    "email": o["email"] or "—",
                    "order_date": o["order_date"].isoformat() if o["order_date"] else None,
                    "order_status": o["order_status"] or "Pending",
                    "payment_status": o["payment_status"] or "Pending",
                    "total_price": float(o["total_price"]) if o["total_price"] is not None else 0.0,
                    "items": items_by_order.get(o["order_id"], []),
                }
                for o in orders
            ]
        }
    finally:
        cursor.close()


@app.patch("/api/admin/orders/{order_id}/status")
def update_order_status(
    order_id: int,
    payload: OrderStatusUpdate,
    _staff: dict = Depends(require_staff),
    db=Depends(get_db),
):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT
                o.order_id,
                o.order_status,
                COALESCE(MAX(p.paymentstatus), 'Pending') AS payment_status
            FROM orders o
            LEFT JOIN order_details od ON od.orders_order_id = o.order_id
            LEFT JOIN payments p ON p.order_details_order_detail_id = od.order_detail_id
            WHERE o.order_id = %s
            GROUP BY o.order_id, o.order_status
            """,
            (order_id,),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Order not found")

        if payload.order_status == "Delivered" and row.get("payment_status") != "Paid":
            raise HTTPException(
                status_code=400,
                detail="Order payment must be Paid before marking as Delivered",
            )

        cursor.execute(
            "UPDATE orders SET order_status = %s WHERE order_id = %s",
            (payload.order_status, order_id),
        )
        db.commit()
        return {
            "status": "success",
            "order_id": order_id,
            "order_status": payload.order_status,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


@app.get("/api/books/{product_id:int}")
def get_book_by_id(
    product_id: int,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    sync_sale_events_by_python_date(db)
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT
                product_id,
                product_name,
                author,
                release_year,
                synopsis,
                price,
                cost_price,
                stock_quantity,
                image_url,
                status,
                product_type_id
            FROM products
            WHERE product_id = %s
            """,
            (product_id,),
        )
        book = cursor.fetchone()
        if not book:
            raise HTTPException(status_code=404, detail=f"Book #{product_id} not found")
        return {
            "book": {
                **book,
                "price": float(book["price"]) if book["price"] is not None else 0.0,
                "cost_price": float(book["cost_price"]) if book["cost_price"] is not None else 0.0,
            }
        }
    finally:
        cursor.close()


@app.patch("/api/books/{product_id}")
def update_book_by_id(
    product_id: int,
    payload: BookUpdate,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    updates = []
    params = []

    if payload.product_name is not None:
        updates.append("product_name = %s")
        params.append(payload.product_name.strip())
    if payload.author is not None:
        updates.append("author = %s")
        params.append(payload.author.strip())
    if payload.release_year is not None:
        updates.append("release_year = %s")
        params.append(payload.release_year)
    if payload.synopsis is not None:
        updates.append("synopsis = %s")
        params.append(payload.synopsis.strip())
    if payload.price is not None:
        updates.append("price = %s")
        params.append(payload.price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if payload.cost_price is not None:
        updates.append("cost_price = %s")
        params.append(payload.cost_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if payload.stock_quantity is not None:
        updates.append("stock_quantity = %s")
        params.append(payload.stock_quantity)
    if payload.image_url is not None:
        updates.append("image_url = %s")
        params.append(payload.image_url.strip())
    if payload.status is not None:
        updates.append("status = %s")
        params.append(payload.status)
    if payload.product_type_id is not None:
        cursor_check = db.cursor(dictionary=True)
        try:
            cursor_check.execute(
                "SELECT product_type_id FROM product_types WHERE product_type_id = %s",
                (payload.product_type_id,),
            )
            if not cursor_check.fetchone():
                raise HTTPException(status_code=400, detail="Invalid product_type_id")
        finally:
            cursor_check.close()
        updates.append("product_type_id = %s")
        params.append(payload.product_type_id)

    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update")

    params.append(product_id)
    cursor = db.cursor()
    try:
        cursor.execute(
            f"UPDATE products SET {', '.join(updates)} WHERE product_id = %s",
            tuple(params),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Book #{product_id} not found")
        db.commit()
        return {"status": "success", "message": f"Book #{product_id} updated!"}
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()

@app.patch("/api/admin/orders/{order_id}/payment")
def update_order_payment_status(
    order_id: int,
    payload: PaymentStatusUpdate,
    _staff: dict = Depends(require_staff),
    db=Depends(get_db),
):
    cursor = db.cursor(dictionary=True)
    try:
        if not getattr(db, "in_transaction", False):
            db.start_transaction()

        cursor.execute(
            "SELECT order_id FROM orders WHERE order_id = %s",
            (order_id,),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Order not found")

        cursor.execute(
            """
            UPDATE payments p
            INNER JOIN order_details od
                ON p.order_details_order_detail_id = od.order_detail_id
            SET
                p.paymentstatus = %s,
                p.payment_date = COALESCE(p.payment_date, NOW())
            WHERE od.orders_order_id = %s
            """,
            (payload.payment_status, order_id),
        )

        if cursor.rowcount == 0:
            cursor.execute(
                """
                SELECT order_detail_id
                FROM order_details
                WHERE orders_order_id = %s
                ORDER BY order_detail_id ASC
                LIMIT 1
                """,
                (order_id,),
            )
            detail_row = cursor.fetchone()
            if not detail_row:
                raise HTTPException(
                    status_code=400,
                    detail="No order_details row found for this order",
                )

            cursor.execute(
                """
                INSERT INTO payments (payment_method, payment_date, paymentstatus, order_details_order_detail_id)
                VALUES ('Cashier', NOW(), %s, %s)
                """,
                (payload.payment_status, detail_row["order_detail_id"]),
            )

        db.commit()
        return {
            "status": "success",
            "order_id": order_id,
            "payment_status": payload.payment_status,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()

@app.post("/api/account/support/{support_id}/reply")
def user_reply_to_support_ticket(
    support_id: int,
    payload: SupportReply,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    reply_text = payload.reply.strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply cannot be empty")

    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT support_id, support_email, support_message
            FROM support
            WHERE support_id = %s AND LOWER(support_email) = LOWER(%s)
            """,
            (support_id, current_user["email"]),
        )
        ticket = cursor.fetchone()
        if not ticket:
            raise HTTPException(status_code=404, detail="Support ticket not found")

        existing_msg = (ticket.get("support_message") or "").strip()
        updated_msg = (
            f"{existing_msg}\n\n[User Reply]: {reply_text}"
            if existing_msg
            else f"[User Reply]: {reply_text}"
        )

        cursor.execute(
            """
            UPDATE support
            SET support_message = %s
            WHERE support_id = %s
            """,
            (updated_msg, support_id),
        )
        db.commit()
        return {
            "status": "success",
            "support_id": support_id,
            "support_message": updated_msg,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()
# --- Task 1: Forgot / Reset Password ---

@app.post("/api/reset-password")
def reset_password(payload: PasswordResetRequest, db=Depends(get_db)):
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT user_id
            FROM users
            WHERE LOWER(user_name) = LOWER(%s)
              AND LOWER(email) = LOWER(%s)
              AND status = 1
            """,
            (payload.username.strip(), payload.email.strip()),
        )
        user = cursor.fetchone()
        if not user:
            raise HTTPException(
                status_code=404,
                detail="No active account matches that username and email.",
            )

        hashed_pw = hash_password(payload.new_password)
        cursor.execute(
            "UPDATE users SET password = %s WHERE user_id = %s",
            (hashed_pw, user["user_id"]),
        )
        db.commit()
        return {
            "status": "success",
            "message": "Password updated successfully. You can now sign in.",
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


@app.post("/api/support/password-reset")
def request_password_reset_support(
    payload: PasswordResetSupportRequest,
    db=Depends(get_db),
):
    username = (payload.username or "").strip()
    email = (payload.email or "").strip()
    if not username and not email:
        raise HTTPException(
            status_code=400,
            detail="Please provide at least a username or an email.",
        )

    support_email = email or f"username:{username}"
    hashed_new_pw = hash_password(payload.new_password)
    details = (payload.message or "").strip()

    formatted_msg = (
        f"[Password Reset Request]\n"
        f"Username: {username or '—'}\n"
        f"Email: {email or '—'}\n"
        f"Note: {details or '—'}\n"
        f"Hashed New Password: {hashed_new_pw}"
    )

    cursor = db.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO support (support_email, support_message)
            VALUES (%s, %s)
            """,
            (support_email, formatted_msg),
        )
        db.commit()
        return {
            "status": "success",
            "message": "Your password reset request has been sent to support.",
            "support_id": cursor.lastrowid,
        }
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


@app.get("/api/admin/users/lookup")
def admin_lookup_user(
    q: str = Query(..., min_length=1, description="Username, email, or user_id"),
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    term = q.strip()
    cursor = db.cursor(dictionary=True)
    try:
        if term.isdigit():
            cursor.execute(
                """
                SELECT user_id, user_name, email, user_type_id, status
                FROM users
                WHERE user_id = %s
                """,
                (int(term),),
            )
        else:
            like = f"%{term}%"
            cursor.execute(
                """
                SELECT user_id, user_name, email, user_type_id, status
                FROM users
                WHERE user_name LIKE %s OR email LIKE %s
                LIMIT 20
                """,
                (like, like),
            )
        return {"users": cursor.fetchall()}
    finally:
        cursor.close()


@app.patch("/api/admin/users/{user_id}/password")
def admin_reset_user_password(
    user_id: int,
    payload: AdminPasswordReset,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    cursor = db.cursor()
    try:
        hashed_pw = hash_password(payload.new_password)
        cursor.execute(
            "UPDATE users SET password = %s WHERE user_id = %s",
            (hashed_pw, user_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="User not found")
        db.commit()
        return {
            "status": "success",
            "message": f"Password updated for user #{user_id}.",
            "user_id": user_id,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()


# --- Task 2: USD -> KHR Exchange Rate ---

@app.get("/api/exchange-rate")
def get_usd_to_khr_rate():
    now = time.time()
    if (
        EXCHANGE_RATE_CACHE["updated_at"] is not None
        and (now - EXCHANGE_RATE_CACHE["fetched_at_ts"]) < EXCHANGE_RATE_TTL_SECONDS
    ):
        return {
            "base": "USD",
            "target": "KHR",
            "rate": EXCHANGE_RATE_CACHE["rate"],
            "updated_at": EXCHANGE_RATE_CACHE["updated_at"],
            "cached": True,
        }

    try:
        req = urllib.request.Request(
            "https://open.er-api.com/v6/latest/USD",
            headers={"User-Agent": "MiniBookShop/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        khr_rate = float(data["rates"]["KHR"])
        updated_at = datetime.now(timezone.utc).isoformat()

        EXCHANGE_RATE_CACHE["rate"] = khr_rate
        EXCHANGE_RATE_CACHE["updated_at"] = updated_at
        EXCHANGE_RATE_CACHE["fetched_at_ts"] = now

        return {
            "base": "USD",
            "target": "KHR",
            "rate": khr_rate,
            "updated_at": updated_at,
            "cached": False,
        }
    except Exception:
        return {
            "base": "USD",
            "target": "KHR",
            "rate": EXCHANGE_RATE_CACHE["rate"],
            "updated_at": EXCHANGE_RATE_CACHE["updated_at"],
            "cached": True,
            "fallback": True,
        }

@app.post("/api/admin/events", status_code=201)
def create_sale_event(
    payload: SaleEventCreate,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    if payload.end_date <= payload.start_date:
        raise HTTPException(status_code=400, detail="end_date must be after start_date")

    if not payload.books:
        raise HTTPException(status_code=400, detail="At least one book is required")

    today = get_db_now(db).date()
    cursor = db.cursor(dictionary=True)
    try:
        validated_items = []
        seen_ids = set()
        for item in payload.books:
            if item.product_id in seen_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Duplicate product #{item.product_id} in request",
                )
            seen_ids.add(item.product_id)

            if item.discount_percent not in DISCOUNT_RATE_MAP:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported discount_percent: {item.discount_percent}",
                )

            cursor.execute(
                "SELECT product_id, product_name, price FROM products WHERE product_id = %s",
                (item.product_id,),
            )
            prod = cursor.fetchone()
            if not prod:
                raise HTTPException(status_code=404, detail=f"Product #{item.product_id} not found")

            cursor.execute(
                """
                SELECT se.sale_event_id, se.sale_type
                FROM event_product_discounts epd
                INNER JOIN sale_events se ON se.sale_event_id = epd.sale_event_id
                WHERE epd.product_id = %s
                  AND epd.is_reverted = 0
                  AND se.start_date < %s
                  AND se.end_date > %s
                LIMIT 1
                """,
                (item.product_id, payload.end_date, max(payload.start_date, today)),
            )
            conflict = cursor.fetchone()
            if conflict:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Book #{item.product_id} ({prod['product_name']}) is already "
                        f"discounted in event '{conflict['sale_type']}' (#{conflict['sale_event_id']})."
                    ),
                )

            validated_items.append((prod, item.discount_percent))

        cursor.execute(
            """
            INSERT INTO sale_events (sale_type, start_date, end_date)
            VALUES (%s, %s, %s)
            """,
            (payload.sale_type.strip(), payload.start_date, payload.end_date),
        )
        sale_event_id = cursor.lastrowid

        for prod, discount_percent in validated_items:
            multiplier = DISCOUNT_RATE_MAP[discount_percent]
            orig_price = Decimal(str(prod["price"])).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            cursor.execute(
                """
                INSERT INTO event_product_discounts (
                    sale_event_id, product_id, multiplier, original_price, is_applied, is_reverted
                )
                VALUES (%s, %s, %s, %s, 0, 0)
                ON DUPLICATE KEY UPDATE
                    multiplier = VALUES(multiplier),
                    original_price = VALUES(original_price),
                    is_reverted = 0
                """,
                (sale_event_id, prod["product_id"], multiplier, orig_price),
            )

        db.commit()
        sync_result = sync_sale_events_by_python_date(db)
        return {
            "status": "success",
            "sale_event_id": sale_event_id,
            "event_id": sale_event_id,
            "sync": sync_result,
        }
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    except Exception as err:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Event sync error: {err}")
    finally:
        cursor.close()


@app.get("/api/sales")
def get_sales_catalog(db=Depends(get_db)):
    sync_sale_events_by_python_date(db)
    now = get_db_now(db)
    today = now.date()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT sale_event_id AS event_id, sale_event_id, sale_type, start_date, end_date
            FROM sale_events
            WHERE start_date <= %s AND end_date > %s
            ORDER BY sale_event_id DESC
            """,
            (today, today),
        )
        active_events = cursor.fetchall()

        cursor.execute(
            """
            SELECT
                p.product_id,
                p.product_name,
                p.author,
                p.image_url,
                p.synopsis,
                p.stock_quantity,
                p.price AS sale_price,
                epd.original_price,
                epd.multiplier AS discount_rate,
                ROUND((1 - epd.multiplier) * 100) AS discount_percent,
                se.sale_event_id AS event_id,
                se.sale_event_id,
                se.sale_type,
                se.start_date,
                se.end_date
            FROM event_product_discounts epd
            INNER JOIN sale_events se ON se.sale_event_id = epd.sale_event_id
            INNER JOIN products p ON p.product_id = epd.product_id
            WHERE se.start_date <= %s
              AND se.end_date > %s
              AND epd.is_applied = 1
              AND epd.is_reverted = 0
            ORDER BY se.sale_event_id DESC, p.product_id ASC
            """,
            (today, today),
        )
        sale_books = cursor.fetchall()
        return {
            "server_time": now.isoformat(timespec="milliseconds"),
            "events": active_events,
            "sale_books": sale_books,
        }
    finally:
        cursor.close()

@app.get("/api/admin/events")
def list_admin_sale_events(
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    sync_sale_events_by_python_date(db)
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT sale_event_id, sale_type, start_date, end_date
            FROM sale_events
            ORDER BY sale_event_id DESC
            """
        )
        events = cursor.fetchall()

        cursor.execute(
            """
            SELECT
                epd.sale_event_id,
                epd.product_id,
                p.product_name,
                p.price AS current_price,
                epd.original_price,
                epd.multiplier,
                ROUND((1 - epd.multiplier) * 100) AS discount_percent,
                epd.is_applied,
                epd.is_reverted
            FROM event_product_discounts epd
            INNER JOIN products p ON p.product_id = epd.product_id
            ORDER BY epd.sale_event_id DESC, epd.product_id ASC
            """
        )
        books_by_event = {}
        for row in cursor.fetchall():
            ev_id = int(row["sale_event_id"])
            books_by_event.setdefault(ev_id, []).append(
                {
                    "product_id": row["product_id"],
                    "product_name": row["product_name"],
                    "current_price": float(row["current_price"]) if row["current_price"] is not None else 0.0,
                    "original_price": float(row["original_price"]) if row["original_price"] is not None else None,
                    "discount_percent": int(row["discount_percent"] or 0),
                    "is_applied": bool(row["is_applied"]) and not bool(row["is_reverted"]),
                }
            )

        return {
            "events": [
                {
                    "sale_event_id": ev["sale_event_id"],
                    "sale_type": ev["sale_type"],
                    "start_date": ev["start_date"].isoformat() if ev["start_date"] else None,
                    "end_date": ev["end_date"].isoformat() if ev["end_date"] else None,
                    "books": books_by_event.get(int(ev["sale_event_id"]), []),
                }
                for ev in events
            ]
        }
    finally:
        cursor.close()


@app.put("/api/admin/events/{sale_event_id}")
def update_admin_sale_event(
    sale_event_id: int,
    payload: SaleEventUpdate,
    _admin: dict = Depends(require_admin),
    db=Depends(get_db),
):
    if payload.end_date <= payload.start_date:
        raise HTTPException(status_code=400, detail="end_date must be after start_date")

    today = get_db_now(db).date()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(
            "SELECT sale_event_id FROM sale_events WHERE sale_event_id = %s",
            (sale_event_id,),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Sale event not found")

        # Revert any currently applied books for this event before replacing assignments
        cursor.execute(
            """
            SELECT epd.product_id, epd.original_price
            FROM event_product_discounts epd
            WHERE epd.sale_event_id = %s
              AND epd.is_applied = 1
              AND epd.is_reverted = 0
              AND epd.original_price IS NOT NULL
            """,
            (sale_event_id,),
        )
        applied_rows = cursor.fetchall()
        cursor.execute("SET @python_sale_gate = 1")
        cursor.execute("SET @sale_update_reason = 'event_edit_reset'")
        for row in applied_rows:
            orig_price = Decimal(str(row["original_price"])).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            cursor.execute(
                "UPDATE products SET price = %s, sale_event_id = NULL WHERE product_id = %s",
                (orig_price, row["product_id"]),
            )
        cursor.execute("SET @python_sale_gate = 0")
        cursor.execute("SET @sale_update_reason = NULL")

        cursor.execute(
            """
            UPDATE sale_events
            SET sale_type = %s, start_date = %s, end_date = %s
            WHERE sale_event_id = %s
            """,
            (payload.sale_type.strip(), payload.start_date, payload.end_date, sale_event_id),
        )

        cursor.execute(
            "DELETE FROM event_product_discounts WHERE sale_event_id = %s",
            (sale_event_id,),
        )

        for item in payload.books:
            product_id = int(item["product_id"])
            discount_percent = int(item["discount_percent"])
            if discount_percent not in DISCOUNT_RATE_MAP:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported discount_percent: {discount_percent}",
                )

            cursor.execute(
                "SELECT price FROM products WHERE product_id = %s",
                (product_id,),
            )
            prod = cursor.fetchone()
            if not prod:
                raise HTTPException(status_code=404, detail=f"Product #{product_id} not found")

            orig_price = Decimal(str(prod["price"])).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            multiplier = DISCOUNT_RATE_MAP[discount_percent]
            cursor.execute(
                """
                INSERT INTO event_product_discounts (
                    sale_event_id, product_id, multiplier, original_price, is_applied, is_reverted
                )
                VALUES (%s, %s, %s, %s, 0, 0)
                """,
                (sale_event_id, product_id, multiplier, orig_price),
            )

        db.commit()
        sync_result = sync_sale_events_by_python_date(db)
        return {"status": "success", "sale_event_id": sale_event_id, "sync": sync_result}
    except HTTPException:
        db.rollback()
        raise
    except mysql.connector.Error as err:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Database error: {err.msg}")
    finally:
        cursor.close()