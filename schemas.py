from pydantic import BaseModel, EmailStr, Field
from typing import List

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