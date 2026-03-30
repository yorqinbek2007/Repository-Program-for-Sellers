import os
import uuid
import logging
from datetime import datetime , timedelta
from pathlib import Path
from typing import List , Optional

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel , Field
from fastapi import FastAPI , APIRouter , HTTPException
from fastapi.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ.get('MONGO_URL')
if not mongo_url:
    raise RuntimeError("MONGO_URL not set in environment")
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ.get('DB_NAME' , 'wms')]

# Create the main app without a prefix
app = FastAPI()

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")


# Pydantic models for Warehouse Management
class Product(BaseModel):
    id: Optional[str] = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    code: str
    barcode: str
    size: str  # e.g., "20x30 cm", "1L"
    location: str  # shelf/rack/section
    quantity: int
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class ProductCreate(BaseModel):
    name: str
    code: str
    barcode: str
    size: str
    location: str
    quantity: int


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    barcode: Optional[str] = None
    size: Optional[str] = None
    location: Optional[str] = None
    quantity: Optional[int] = None


class StockMovement(BaseModel):
    id: Optional[str] = Field(default_factory=lambda: str(uuid.uuid4()))
    product_id: str
    product_name: str
    movement_type: str  # "uzum", "stores", "added", "removed"
    quantity: int
    previous_quantity: int
    new_quantity: int
    date: datetime = Field(default_factory=datetime.utcnow)
    notes: Optional[str] = None


class StockMovementCreate(BaseModel):
    product_id: str
    movement_type: str
    quantity: int
    notes: Optional[str] = None


class LowStockAlert(BaseModel):
    id: Optional[str] = Field(default_factory=lambda: str(uuid.uuid4()))
    product_id: str
    product_name: str
    current_quantity: int
    threshold: int = 10
    created_at: datetime = Field(default_factory=datetime.utcnow)
    is_resolved: bool = False


# Helper to normalize Mongo documents for Pydantic models
def convert_objectid(document: dict) -> dict:
    if not document:
        return {}
    doc = dict(document)
    # If we have a stored 'id' field, keep it; otherwise map Mongo _id to id
    if "_id" in doc and "id" not in doc:
        doc["id"] = str(doc["_id"])
    # remove _id to avoid unexpected fields in Pydantic models
    doc.pop("_id" , None)
    return doc


# Routes
@api_router.post("/products" , response_model=Product)
async def create_product(product: ProductCreate):
    product_data = product.dict()
    # Build full product with id and timestamps
    product_obj = Product(**product_data)
    product_dict = product_obj.dict()
    # Check barcode uniqueness
    existing = await db.products.find_one({"barcode": product_obj.barcode})
    if existing:
        raise HTTPException(status_code=400 , detail="Barcode already exists")
    # Insert with explicit id
    await db.products.insert_one(product_dict)
    # Create initial stock movement
    movement = StockMovement(
        product_id=product_obj.id ,
        product_name=product_obj.name ,
        movement_type="added" ,
        quantity=product_obj.quantity ,
        previous_quantity=0 ,
        new_quantity=product_obj.quantity ,
        notes="Initial stock"
    )
    await db.stock_movements.insert_one(movement.dict())
    return product_obj


@api_router.get("/products" , response_model=List[Product])
async def get_products(skip: int = 0 , limit: int = 100):
    cursor = db.products.find().skip(skip).limit(limit)
    products = await cursor.to_list(length=limit)
    return [Product(**convert_objectid(p)) for p in products]


@api_router.get("/products/{product_id}" , response_model=Product)
async def get_product(product_id: str):
    product = await db.products.find_one({"id": product_id})
    if not product:
        raise HTTPException(status_code=404 , detail="Product not found")
    return Product(**convert_objectid(product))


@api_router.get("/products/barcode/{barcode}" , response_model=Product)
async def get_product_by_barcode(barcode: str):
    product = await db.products.find_one({"barcode": barcode})
    if not product:
        raise HTTPException(status_code=404 , detail="Product not found")
    return Product(**convert_objectid(product))


@api_router.put("/products/{product_id}" , response_model=Product)
async def update_product(product_id: str , product_update: ProductUpdate):
    product = await db.products.find_one({"id": product_id})
    if not product:
        raise HTTPException(status_code=404 , detail="Product not found")
    update_data = {k: v for k , v in product_update.dict().items() if v is not None}
    if update_data:
        update_data["updated_at"] = datetime.utcnow()
        await db.products.update_one({"id": product_id} , {"$set": update_data})
    updated_product = await db.products.find_one({"id": product_id})
    return Product(**convert_objectid(updated_product))


@api_router.delete("/products/{product_id}")
async def delete_product(product_id: str):
    result = await db.products.delete_one({"id": product_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404 , detail="Product not found")
    return {"message": "Product deleted successfully"}


# Stock Movement Routes
@api_router.post("/stock-movements" , response_model=StockMovement)
async def create_stock_movement(movement: StockMovementCreate):
    product = await db.products.find_one({"id": movement.product_id})
    if not product:
        raise HTTPException(status_code=404 , detail="Product not found")
    current_quantity = product.get("quantity" , 0)
    if movement.movement_type in ["uzum" , "stores" , "removed"]:
        new_quantity = current_quantity - movement.quantity
    else:  # "added" or others
        new_quantity = current_quantity + movement.quantity
    if new_quantity < 0:
        raise HTTPException(status_code=400 , detail="Insufficient stock")
    movement_obj = StockMovement(
        product_id=movement.product_id ,
        product_name=product.get("name" , "") ,
        movement_type=movement.movement_type ,
        quantity=movement.quantity ,
        previous_quantity=current_quantity ,
        new_quantity=new_quantity ,
        notes=movement.notes
    )
    await db.products.update_one(
        {"id": movement.product_id} ,
        {"$set": {"quantity": new_quantity , "updated_at": datetime.utcnow()}}
    )
    await db.stock_movements.insert_one(movement_obj.dict())
    # Low stock alert
    if new_quantity <= 10:
        alert = LowStockAlert(
            product_id=movement.product_id ,
            product_name=product.get("name" , "") ,
            current_quantity=new_quantity
        )
        existing_alert = await db.low_stock_alerts.find_one({
            "product_id": movement.product_id ,
            "is_resolved": False
        })
        if not existing_alert:
            await db.low_stock_alerts.insert_one(alert.dict())
    return movement_obj


@api_router.get("/stock-movements" , response_model=List[StockMovement])
async def get_stock_movements(skip: int = 0 , limit: int = 100):
    cursor = db.stock_movements.find().sort("date" , -1).skip(skip).limit(limit)
    movements = await cursor.to_list(length=limit)
    return [StockMovement(**convert_objectid(m)) for m in movements]


@api_router.get("/stock-movements/product/{product_id}" , response_model=List[StockMovement])
async def get_product_movements(product_id: str):
    movements = await db.stock_movements.find({"product_id": product_id}).sort("date" , -1).to_list(length=100)
    return [StockMovement(**convert_objectid(m)) for m in movements]


# Reports Routes
@api_router.get("/reports/uzum")
async def get_uzum_report():
    movements = await db.stock_movements.find({"movement_type": "uzum"}).to_list(length=1000)
    total_quantity = sum(m.get("quantity" , 0) for m in movements)
    return {
        "type": "uzum" ,
        "total_quantity": total_quantity ,
        "movements": [StockMovement(**convert_objectid(m)) for m in movements]
    }


@api_router.get("/reports/stores")
async def get_stores_report():
    movements = await db.stock_movements.find({"movement_type": "stores"}).to_list(length=1000)
    total_quantity = sum(m.get("quantity" , 0) for m in movements)
    return {
        "type": "stores" ,
        "total_quantity": total_quantity ,
        "movements": [StockMovement(**convert_objectid(m)) for m in movements]
    }


@api_router.get("/reports/daily/{date}")
async def get_daily_report(date: str):
    try:
        report_date = datetime.strptime(date , "%Y-%m-%d")
        start = report_date.replace(hour=0 , minute=0 , second=0 , microsecond=0)
        end = report_date.replace(hour=23 , minute=59 , second=59 , microsecond=999999)
    except ValueError:
        raise HTTPException(status_code=400 , detail="Invalid date format. Use YYYY-MM-DD")
    movements = await db.stock_movements.find({
        "date": {"$gte": start , "$lte": end}
    }).to_list(length=1000)
    return {
        "date": date ,
        "total_movements": len(movements) ,
        "movements": [StockMovement(**convert_objectid(m)) for m in movements]
    }


# Low Stock Alerts
@api_router.get("/alerts/low-stock" , response_model=List[LowStockAlert])
async def get_low_stock_alerts():
    alerts = await db.low_stock_alerts.find({"is_resolved": False}).sort("created_at" , -1).to_list(length=100)
    return [LowStockAlert(**convert_objectid(a)) for a in alerts]


@api_router.put("/alerts/{alert_id}/resolve")
async def resolve_alert(alert_id: str):
    result = await db.low_stock_alerts.update_one(
        {"id": alert_id} ,
        {"$set": {"is_resolved": True}}
    )
    if result.modified_count == 0:
        raise HTTPException(status_code=404 , detail="Alert not found")
    return {"message": "Alert resolved"}


# Dashboard Stats
@api_router.get("/dashboard/stats")
async def get_dashboard_stats():
    total_products = await db.products.count_documents({})
    low_stock_count = await db.low_stock_alerts.count_documents({"is_resolved": False})
    products = await db.products.find().to_list(length=1000)
    total_items = sum(p.get("quantity" , 0) for p in products)
    week_ago = datetime.utcnow() - timedelta(days=7)
    recent_movements = await db.stock_movements.count_documents({"date": {"$gte": week_ago}})
    return {
        "total_products": total_products ,
        "total_items": total_items ,
        "low_stock_alerts": low_stock_count ,
        "recent_movements": recent_movements
    }


# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware ,
    allow_credentials=True ,
    allow_origins=["*"] ,
    allow_methods=["*"] ,
    allow_headers=["*"] ,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO ,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()
