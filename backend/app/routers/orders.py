from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..auth import get_current_user
from ..database import get_db
from ..models import Order, User
from ..schemas import OrderCreate, OrderOut
from ..telegram import notify_admins

router = APIRouter(prefix="/orders", tags=["orders"])

@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
def create_order(data: OrderCreate, background_tasks: BackgroundTasks, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    order = Order(user_id=user.id, service=data.service.strip(), details=data.details.strip())
    db.add(order)
    db.commit()
    db.refresh(order)
    background_tasks.add_task(notify_admins, f"🛠️ طلب جديد #{order.id}\nالخدمة: {order.service}")
    return order

@router.get("", response_model=list[OrderOut])
def list_orders(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return list(db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())))
