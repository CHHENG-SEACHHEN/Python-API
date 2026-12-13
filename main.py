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
import os

from database import get_db
from schemas import UserSignup, UserSignin, CheckoutRequest
from security import hash_password, verify_password, create_access_token, verify_token
import mysql.connector

BASE_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "access_token"
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"

app = FastAPI(title="Mini Book Shop API") 

# Mount static assets (CSS/JS/images) and initialize Jinja2 templates
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # Replace ' * ' with actual domain when deploying
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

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

# --- HTML Page Routes ---
@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(request, "home.html", {})

@app.get("/about")
def about(request: Request):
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


# --- API Endpoints ---
@app.get("/api/books")
def search_books(
    q: str = Query(default="", description="Search by title or author"),
    db=Depends(get_db),
):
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
    
@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"message": "Logged out", "redirect": "/login"}

@app.post("/api/checkout")
def checkout(order: CheckoutRequest, current_user: dict = Depends(get_current_user), db=Depends(get_db)):
    if not order.items:
        raise HTTPException(status_code=400, detail="Cart is empty")
    cursor = db.cursor(dictionary=True)
    try:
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