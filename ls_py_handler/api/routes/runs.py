import asyncio
import uuid
from typing import Any, Dict, List, Optional

import asyncpg
import orjson
import msgpack
from aiobotocore.session import get_session
#added background tasks import for passive s3 uploads
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from pydantic import UUID4, BaseModel, Field
import pytest
from ls_py_handler.config.settings import settings

#adding redis for caching -> sync redis avoids event loop issues, minimal overhead difference
import redis
from concurrent.futures import ThreadPoolExecutor
import redis.asyncio as redis_async
import hashlib

redis_client = redis.Redis(
    host='localhost',
    port=6379,
    decode_responses=False
)

executor = ThreadPoolExecutor(max_workers=4)

async def redis_get(key: str):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(executor, redis_client.get, key)

async def redis_setex(key: str, time: int, value: bytes):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(executor, redis_client.setex, key, time, value)

router = APIRouter(prefix="/runs", tags=["runs"])

# Batching of runs to minimize db trips
MAX_RUNS_PER_REQUEST = 10000 
BATCH_SIZE = 500 #optimal 

class Run(BaseModel):
    id: Optional[UUID4] = Field(default_factory=uuid.uuid4)
    trace_id: UUID4
    name: str
    inputs: Dict[str, Any] = {}
    outputs: Dict[str, Any] = {}
    metadata: Dict[str, Any] = {}


async def get_db_conn():
    """Get a database connection."""
    conn = await asyncpg.connect(
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        database=settings.DB_NAME,
        host=settings.DB_HOST,
        port=settings.DB_PORT,
    )
    try:
        yield conn
    finally:
        await conn.close()


async def get_s3_client():
    """Get an S3 client for MinIO."""
    session = get_session()
    async with session.create_client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL,
        aws_access_key_id=settings.S3_ACCESS_KEY,
        aws_secret_access_key=settings.S3_SECRET_KEY,
        region_name=settings.S3_REGION,
    ) as client:
        yield client

@router.post("", status_code=status.HTTP_201_CREATED)
async def create_runs(
    runs: List[Run],
    background_tasks: BackgroundTasks,
    db: asyncpg.Connection = Depends(get_db_conn),
    s3: Any = Depends(get_s3_client),
):
    if not runs:
        raise HTTPException(status_code=400, detail="No runs provided")
    
    if len(runs) > 10000:
        raise HTTPException(status_code=400, detail="Max 10,000 runs per request")

    batch_id = str(uuid.uuid4())
    object_key = f"batches/{batch_id}.msgpack"
    
    run_dicts = [run.model_dump(mode='json') for run in runs]
    batch_data = msgpack.packb(run_dicts)


    # Background S3 upload
    async def upload_batch():
        await s3.put_object(
            Bucket=settings.S3_BUCKET_NAME,
            Key=object_key,
            Body=batch_data,
            ContentType="application/msgpack",
        )
    background_tasks.add_task(upload_batch)

    # Prepare values
    ref = f"s3://{settings.S3_BUCKET_NAME}/{object_key}"
    values = [
        (run.id, run.trace_id, run.name, f"{ref}#{run.id}", f"{ref}#{run.id}", f"{ref}#{run.id}")
        for run in runs
    ]
    
    # Insert in chunks of 500
    BATCH_SIZE = 500
    for i in range(0, len(values), BATCH_SIZE):
        chunk = values[i:i + BATCH_SIZE]
        await db.executemany(
            """
            INSERT INTO runs (id, trace_id, name, inputs, outputs, metadata)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            chunk
        )
    
    return {
        "status": "created",
        "run_ids": [str(run.id) for run in runs],
        "batch_id": batch_id
    }


@router.get("/{run_id}", status_code=status.HTTP_200_OK)
async def get_run(
    run_id: UUID4,
    db: asyncpg.Connection = Depends(get_db_conn),
    s3: Any = Depends(get_s3_client),
):
    
    """
    Get a run by its ID with caching.
    First call: fetches from PostgreSQL + MinIO (100-500ms)
    Cached calls: returns from Redis instantly (5-10ms)
    
    """
    cache_key = f"run:{run_id}"
    
    # Check the cache first to avoid DB and S3 calls
    cached = await redis_get(cache_key)
    if cached:
        return orjson.loads(cached)
    
    # Cache miss - we have to fetch from the database
    """
    Get a run by its ID.
    """
    # Fetch the run from the PG
    row = await db.fetchrow(
        """
        SELECT id, trace_id, name, inputs, outputs, metadata
        FROM runs
        WHERE id = $1
        """,
        run_id,
    )

    if not row:
        raise HTTPException(status_code=404, detail=f"Run with ID {run_id} not found")

    run_data = dict(row)

    # Parse S3 reference
    s3_ref = run_data["inputs"]
    bucket = settings.S3_BUCKET_NAME
    key = s3_ref.replace(f"s3://{bucket}/", "").split("#")[0]
    
    # Fetch the batch
    response = await s3.get_object(Bucket=bucket, Key=key)
    async with response["Body"] as stream:
        batch_data = await stream.read()
    
    batch = msgpack.unpackb(batch_data)
    run = next((r for r in batch if r["id"] == str(run_id)), None)
    
    # Return actual data from the run result
    result = {
        "id": str(run_data["id"]),
        "trace_id": str(run_data["trace_id"]),
        "name": run_data["name"],
        "inputs": run.get("inputs", {}),
        "outputs": run.get("outputs", {}),
        "metadata": run.get("metadata", {}),
    }
    await redis_setex(cache_key, 3600, orjson.dumps(result))
    
    return result

