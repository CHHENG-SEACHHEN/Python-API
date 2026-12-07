from pydantic import BaseModel, EmailStr, Field
from typing import List, Optional

class UserSignup(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    email: EmailStr
    password: str = Field(..., min_length=6)
    agreed: bool = False

class UserSignin(BaseModel):
    username: str
    password: str
    agreed: bool = False

class CartItem(BaseModel):
    book_id: int
    quantity: int = Field(..., gt=0)

class CheckoutRequest(BaseModel):
    user_id: int
    items: List[CartItem]

class CheckoutItem(BaseModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(ge=1)

class CheckoutRequest(BaseModel):
    user_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    shipping_address: Optional[str] = None
    payment_method: str = Field(default="Cash on Delivery")
    items: list[CheckoutItem] = Field(min_length=1)