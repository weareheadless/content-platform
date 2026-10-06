from qdrant_client import QdrantClient, models
from lib.table_builder import group_inventory, build_inventory_table
import os, re
from dotenv import load_dotenv
load_dotenv()

qc = QdrantClient(os.getenv('QDRANT_URL'), api_key=os.getenv('QDRANT_API_KEY'), check_compatibility=False)
points, _ = qc.scroll('seo_optimized_listings', scroll_filter=models.Filter(must=[models.FieldCondition(key='development_name', match=models.MatchValue(value='Zonna'))]), limit=1, with_payload=True)
if points:
    processed = group_inventory(points[0].payload.get('unit_prices', []))
    mxn_rate = 17.48
    html = build_inventory_table(processed, mxn_rate)
    prices = re.findall(r'\$\d[\d,]+', html)
    print('First 10 prices in table:', prices[:10])
    print('Before: $24,308,379 USD (Unit 101 raw)')
    print('After conversion at 17.48: ${:,.0f} USD'.format(24308379/17.48))
