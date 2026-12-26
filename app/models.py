from typing import Literal
from decimal import Decimal
from pydantic import BaseModel, Field, AliasChoices, model_validator

class Point(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)

class ActorBatch(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=500)
    customers: int = Field(ge=0, le=500)
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10)

class Register(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    role: Literal["customer", "restaurant", "rider"] = "customer"
    capacity: int = Field(default=2, ge=1, le=10)
    location: Point | None = None

class Login(BaseModel):
    email: str
    password: str = Field(max_length=128)

class Item(BaseModel):
    name: str = Field(default="Item", max_length=150)
    quantity: int = Field(default=1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty"))
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2,
                           validation_alias=AliasChoices("price", "unit_price", "amount", "unitPrice"))

class OrderCreate(BaseModel):
    restaurant_id: str = Field(min_length=1, max_length=100)
    items: list[Item] = Field(default_factory=list, max_length=100)
    total: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2,
                                         validation_alias=AliasChoices("total", "amount"))
    pickup: Point | None = Field(default=None, validation_alias=AliasChoices("pickup", "pickup_location", "restaurant_location"))
    dropoff: Point | None = Field(default=None, validation_alias=AliasChoices("dropoff", "delivery", "delivery_location", "dropoff_location", "delivery_address", "customer_location"))

    @model_validator(mode="before")
    @classmethod
    def flat_coordinates(cls, values):
        if not isinstance(values, dict):
            return values
        values = dict(values)
        for key, prefixes in {"pickup": ["pickup", "restaurant"], "dropoff": ["dropoff", "delivery", "customer"]}.items():
            if key not in values:
                for prefix in prefixes:
                    if prefix+"_lat" in values and prefix+"_lng" in values:
                        values[key] = {"lat":values[prefix+"_lat"],"lng":values[prefix+"_lng"]}
                        break
        return values

    @model_validator(mode="after")
    def check_total(self):
        if self.items:
            sum_total = sum((i.quantity * i.price for i in self.items), Decimal(0))
            if self.total is None:
                self.total = sum_total
            if self.total != sum_total:
                raise ValueError("total must equal the sum of item prices")
        if self.total is None or self.total <= 0:
            raise ValueError("a positive total or priced items is required")
        return self

class StatusChange(BaseModel):
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]

class PaymentData(BaseModel):
    order_id: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)

class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=150)
    type: Literal["payment.succeeded"]
    data: PaymentData

class SupportQuestion(BaseModel):
    order_id: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=1000, validation_alias=AliasChoices("question", "message"))
