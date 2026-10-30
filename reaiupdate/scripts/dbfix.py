#!/usr/bin/env python3
import logging
import os
import time
import requests
import argparse
import re
from pathlib import Path

from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.http.models import PointStruct, VectorParams, Distance
from qdrant_client.models import PayloadSchemaType

# -------------------------------
# Configuration
# -------------------------------
# Credentials come from the repository .env, never from source.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
TOGETHER_API_KEY = os.getenv("TOGETHER_API_KEY", "")
TOGETHER_EMBEDDING_MODEL = "BAAI/bge-large-en-v1.5"

QDRANT_URL = os.getenv("QDRANT_URL", "")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "")
DEVELOPMENTS_COLLECTION = "rivieramaya-db"

if not QDRANT_URL or not QDRANT_API_KEY:
    raise SystemExit("QDRANT_URL and QDRANT_API_KEY must be set (see reaiupdate/.env)")

# -------------------------------
# Logging Setup
# -------------------------------
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s')

# -------------------------------
# Argument Parsing
# -------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description="Update the vector field and ensure payload index for all points in Qdrant.")
    parser.add_argument("--batch_size", type=int, default=10, help="Number of points to process per batch.")
    parser.add_argument("--scroll_timeout", type=int, default=120, help="Timeout for scroll requests in seconds.")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay in seconds between processing each point.")
    return parser.parse_args()

# -------------------------------
# Together.ai Embedding Function
# -------------------------------
def get_embedding(text):
    try:
        response = requests.post(
            "https://api.together.xyz/v1/embeddings",
            headers={"Authorization": f"Bearer {TOGETHER_API_KEY}"},
            json={"model": TOGETHER_EMBEDDING_MODEL, "input": text}
        )
        response.raise_for_status()
        return response.json()["data"][0]["embedding"]
    except Exception as e:
        logging.error(f"Error fetching embedding: {e}")
        return [0.0] * 1024

# -------------------------------
# Text Construction
# -------------------------------
def safe_str(val):
    return "" if val is None else str(val).strip()

def join_list(val):
    if isinstance(val, list):
        return ", ".join(safe_str(item) for item in val)
    return safe_str(val)

def build_combined_text(payload):
    return f"""
    {safe_str(payload.get('development_name'))} in {safe_str(payload.get('city'))} - {safe_str(payload.get('region'))}.
    Property type: {safe_str(payload.get('property_type'))}, Delivery: {safe_str(payload.get('delivery'))}.
    Summary: {safe_str(payload.get('summary'))}
    Details: {safe_str(payload.get('details'))}
    Amenities: {join_list(payload.get('amenities_list'))}
    Location Features: {join_list(payload.get('location_features'))}
    Developer: {safe_str(payload.get('developer_details'))}
    Typology: {safe_str(payload.get('typology_details'))}
    Price Range: {safe_str(payload.get('price_range'))}
    """

# -------------------------------
# Bedroom Extraction
# -------------------------------
def extract_bedroom_numbers(payload):
    """
    Try to extract the list of bedroom counts from 'typology_details' or 'bedroom_options'.
    """
    bedrooms_set = set()

    typology_text = safe_str(payload.get("typology_details"))
    options_list = payload.get("bedroom_options") or []

    # Extract numbers from typology_details (e.g., "1-bedroom, 2-bedroom, 3-bedroom")
    matches = re.findall(r"\b(\d+)\s*[-]?\s*bedroom", typology_text, re.IGNORECASE)
    for m in matches:
        bedrooms_set.add(int(m))

    # Extract numbers from bedroom_options (e.g., "2-bedroom units (20 apartments)")
    for item in options_list:
        item_str = str(item) if item is not None else ""
        found = re.findall(r"\b(\d+)\s*[-]?\s*bedroom", item_str, re.IGNORECASE)
        for num in found:
            bedrooms_set.add(int(num))

    return sorted(bedrooms_set) if bedrooms_set else None

# -------------------------------
# Point Update
# -------------------------------
def update_point(client, point):
    payload = point.payload
    enriched_text = build_combined_text(payload)
    vector = get_embedding(enriched_text)

    # Add normalized text fields
    payload["combined_text"] = enriched_text
    payload["normalized_development_name"] = f"{safe_str(payload.get('development_name')).lower()} {safe_str(payload.get('city')).lower()}"

    # ➕ Extract and add bedrooms field
    bedrooms = extract_bedroom_numbers(payload)
    if bedrooms:
        payload["bedrooms"] = bedrooms

    updated_point = PointStruct(id=point.id, vector=vector, payload=payload)
    client.upsert(DEVELOPMENTS_COLLECTION, points=[updated_point])
    logging.info(f"Updated point ID {point.id} with bedrooms={bedrooms}")

# -------------------------------
# Index Creation
# -------------------------------
def ensure_payload_indexes(client):
    index_fields = ["city", "property_type", "region", "delivery", "price_range", "development_name", "normalized_development_name", "bedrooms"]
    for field in index_fields:
        try:
            client.create_payload_index(
                collection_name=DEVELOPMENTS_COLLECTION,
                field_name=field,
                field_schema=PayloadSchemaType.keyword
            )
            logging.info(f"Created index for field: {field}")
        except Exception as e:
            logging.warning(f"Index for field '{field}' might already exist or failed: {e}")

# -------------------------------
# Scroll & Update All Points
# -------------------------------
def update_all_points(client, batch_size, scroll_timeout, delay):
    offset = 0
    total = 0
    while True:
        points, _ = client.scroll(collection_name=DEVELOPMENTS_COLLECTION, limit=batch_size, offset=offset, timeout=scroll_timeout)
        if not points:
            break
        for point in points:
            update_point(client, point)
            time.sleep(delay)
            total += 1
        offset += batch_size
    logging.info(f"Updated {total} total points.")

# -------------------------------
# Qdrant Setup
# -------------------------------
def setup_qdrant():
    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=30)
    if not client.collection_exists(collection_name=DEVELOPMENTS_COLLECTION):
        logging.info("Collection doesn't exist. Creating...")
        client.create_collection(
            DEVELOPMENTS_COLLECTION,
            vectors_config=VectorParams(size=1024, distance=Distance.COSINE)
        )
    ensure_payload_indexes(client)
    return client

# -------------------------------
# Main
# -------------------------------
def main():
    args = parse_args()
    client = setup_qdrant()
    update_all_points(client, args.batch_size, args.scroll_timeout, args.delay)

if __name__ == "__main__":
    main()

