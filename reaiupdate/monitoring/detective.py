import os
import json
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

load_dotenv()

# Config
dev_name = "Aruna" # REPLACE THIS WITH YOUR DEVELOPMENT NAME
client = QdrantClient(url=os.getenv("QDRANT_URL"), api_key=os.getenv("QDRANT_API_KEY"))

print(f"--- HUNTING FOR DUPLICATES: {dev_name} ---")

# 1. Fetch ALL records matching the name (limit 100 to catch all dupes)
points, _ = client.scroll(
    collection_name="seo_optimized_listings",
    scroll_filter=models.Filter(must=[
        models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))
    ]),
    limit=100,
    with_payload=True
)

print(f"Found {len(points)} record(s).")

for p in points:
    price = p.payload.get('q_price_usd_min', 'N/A')
    def_price = p.payload.get('default_price_min', 'N/A')
    webflow_id = p.payload.get('webflow_item_id', 'None')
    
    print(f"\nID: {p.id}")
    print(f"   Webflow ID: {webflow_id}")
    print(f"   Price (q_price): {price}")
    print(f"   Price (default): {def_price}")

    # Check if this is the 'bad' one
    if str(price) == "13605" or str(price) == "13605.0":
        print("   >>> 🚨 THIS IS THE GHOST RECORD WITH OLD DATA <<<")
        # Uncomment the next line to auto-delete the ghost record immediately
        # client.delete(collection_name="seo_optimized_listings", points_selector=[p.id])
        # print("   >>> 🗑️ DELETED GHOST RECORD <<<")
