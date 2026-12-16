import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import List, Literal, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import DateTime, Integer, String, create_engine, func, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from chaos import create_chaos_router

DATABASE_URL = (
    f"postgresql+psycopg://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
    f"@{os.environ.get('POSTGRES_HOST', 'db')}:5432/{os.environ['POSTGRES_DB']}"
)
S3_BUCKET = os.environ["S3_BUCKET"]
S3_REGION = os.environ.get("S3_REGION", "us-east-1")
PUT_TTL = int(os.environ.get("PUT_URL_TTL", 300))
GET_TTL = int(os.environ.get("GET_URL_TTL", 300))


def _client(endpoint: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name=S3_REGION,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


# Internal client talks directly to S3 inside Docker network;
# public client signs presigned URLs for external clients via Nginx TLS 1.3.
s3_internal = _client(os.environ["S3_ENDPOINT"])
s3_public = _client(os.environ.get("S3_PUBLIC_ENDPOINT", os.environ["S3_ENDPOINT"]))

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_use_lifo=True,
)
SessionLocal = sessionmaker(bind=engine)


class Base(DeclarativeBase):
    pass


class Image(Base):
    __tablename__ = "images"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    author: Mapped[str] = mapped_column(String(200), index=True)
    content_type: Mapped[str] = mapped_column(String(100))
    s3_key: Mapped[str] = mapped_column(String(500), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


@asynccontextmanager
async def lifespan(app: FastAPI):
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(424242)"))
        Base.metadata.create_all(bind=conn)
    yield


app = FastAPI(title="Images S3 service", lifespan=lifespan)


def get_db():
    with SessionLocal() as db:
        yield db


app.include_router(create_chaos_router(get_db))


class ImageCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    author: str = Field(min_length=1, max_length=200)
    filename: str = Field(min_length=1, max_length=200, examples=["image.png"])
    content_type: Literal["image/png"]

    @field_validator("filename")
    @classmethod
    def validate_png_filename(cls, filename: str) -> str:
        if not filename.lower().endswith(".png"):
            raise ValueError("filename must end with .png")
        return filename


class ImageCreated(BaseModel):
    id: int
    s3_key: str
    upload_url: str
    required_content_type: str
    expires_in: int


class ImageOut(BaseModel):
    id: int
    title: str
    author: str
    content_type: str
    s3_key: str
    created_at: datetime
    download_url: str
    expires_in: int


def make_key(filename: str) -> str:
    safe = os.path.basename(filename).replace(" ", "_")
    return f"images/{uuid.uuid4()}_{safe}"


def to_out(image: Image) -> ImageOut:
    url = s3_public.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": image.s3_key,
            "ResponseContentType": image.content_type,
            "ResponseContentDisposition": "inline",
        },
        ExpiresIn=GET_TTL,
    )
    return ImageOut(
        id=image.id, title=image.title, author=image.author,
        content_type=image.content_type, s3_key=image.s3_key,
        created_at=image.created_at, download_url=url, expires_in=GET_TTL,
    )


@app.post("/images", response_model=ImageCreated, status_code=201)
def create_image(data: ImageCreate, db: Session = Depends(get_db)):
    key = make_key(data.filename)
    image = Image(title=data.title, author=data.author,
                  content_type=data.content_type, s3_key=key)
    db.add(image)
    db.commit()
    db.refresh(image)
    url = s3_public.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": data.content_type},
        ExpiresIn=PUT_TTL,
    )
    return ImageCreated(id=image.id, s3_key=key, upload_url=url,
                        required_content_type=data.content_type, expires_in=PUT_TTL)


@app.get("/images", response_model=List[ImageOut])
def list_images(author: Optional[str] = Query(None), db: Session = Depends(get_db)):
    stmt = select(Image).order_by(Image.id)
    if author:
        stmt = stmt.where(Image.author.ilike(f"%{author}%"))
    return [to_out(t) for t in db.scalars(stmt)]


@app.get("/images/{image_id}", response_model=ImageOut)
def get_image(image_id: int, db: Session = Depends(get_db)):
    image = db.get(Image, image_id)
    if not image:
        raise HTTPException(404, "Image not found")
    return to_out(image)


@app.delete("/images/{image_id}", status_code=204)
def delete_image(image_id: int, db: Session = Depends(get_db)):
    image = db.get(Image, image_id)
    if not image:
        raise HTTPException(404, "Image not found")
    try:
        s3_internal.delete_object(Bucket=S3_BUCKET, Key=image.s3_key)
    except ClientError as e:
        raise HTTPException(502, f"S3 error: {e}")
    db.delete(image)
    db.commit()
