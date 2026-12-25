from pydantic import BaseModel, EmailStr, Field
from typing import List, Optional
from typing import Literal, Optional
from decimal import Decimal
from datetime import date

DISCOUNT_MULTIPLIERS = {
    10: Decimal("0.90"),
    15: Decimal("0.85"),
    20: Decimal("0.80"),
    25: Decimal("0.75"),
    30: Decimal("0.70"),
    50: Decimal("0.50"),
}

class UserSignup(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    email: EmailStr
    password: str = Field(..., min_length=6)
    agreed: bool = False

class UserSignin(BaseModel):
    username: str
    email: str
    password: str
    agreed: bool = False

class CartItem(BaseModel):
    book_id: int
    quantity: int = Field(..., gt=0)

class CheckoutItem(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(ge=1)

class CheckoutRequest(BaseModel):
    user_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    shipping_address: str
    payment_method: str
    paymentstatus: Literal["Pending", "Paid"] = "Pending"
    items: list[CheckoutItem]

class SupportCreate(BaseModel):
    email: Optional[str] = None
    message: str = Field(..., min_length=1, max_length=1000)

class SupportReply(BaseModel):
    reply: str = Field(..., min_length=1, max_length=2000)

class BookCreate(BaseModel):
    product_name: str = Field(..., min_length=1, max_length=100)
    author: str = Field(..., min_length=1, max_length=150)
    release_year: int | None = Field(default=None, ge=0, le=9999)
    synopsis: str = Field(..., min_length=1)
    price: Decimal = Field(..., ge=0)
    cost_price: Decimal = Field(..., ge=0)
    stock_quantity: int = Field(..., ge=0)
    image_url: str = Field(..., min_length=1, max_length=2000)
    status: int = Field(default=1, ge=0, le=1)
    product_type_id: int = Field(..., ge=1)

class OrderStatusUpdate(BaseModel):
    order_status: Literal["Pending", "Delivered"]

class PaymentStatusUpdate(BaseModel):
    payment_status: Literal["Pending", "Paid"]


class BookUpdate(BaseModel):
    product_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    author: Optional[str] = Field(default=None, min_length=1, max_length=150)
    release_year: Optional[int] = Field(default=None, ge=0, le=9999)
    synopsis: Optional[str] = Field(default=None, min_length=1)
    price: Optional[Decimal] = Field(default=None, ge=0)
    cost_price: Optional[Decimal] = Field(default=None, ge=0)
    stock_quantity: Optional[int] = Field(default=None, ge=0)
    image_url: Optional[str] = Field(default=None, min_length=1, max_length=2000)
    status: Optional[int] = Field(default=None, ge=0, le=1)
    product_type_id: Optional[int] = Field(default=None, ge=1)
    
class PasswordResetRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    email: EmailStr
    new_password: str = Field(..., min_length=6)

class PasswordResetSupportRequest(BaseModel):
    email: Optional[EmailStr] = None
    username: Optional[str] = Field(default=None, max_length=50)
    new_password: str = Field(..., min_length=6)
    message: Optional[str] = Field(default="User requested a password reset via support.", max_length=1000)

class AdminPasswordReset(BaseModel):
    new_password: str = Field(..., min_length=6) 

class EventBookItem(BaseModel):
    product_id: int = Field(..., ge=1)
    discount_percent: Literal[10, 15, 20, 25, 30, 50]

class SaleEventCreate(BaseModel):
    sale_type: str = Field(..., min_length=1, max_length=200)
    start_date: date
    end_date: date
    books: List[EventBookItem] = Field(default_factory=list)

class SaleEventAddBooks(BaseModel):
    books: List[EventBookItem] = Field(..., min_length=1)

class SaleEventUpdate(BaseModel):
    sale_type: str = Field(..., min_length=1, max_length=100)
    start_date: date
    end_date: date
    books: list[dict] = Field(default_factory=list)