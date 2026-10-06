# minimal_test.py - FINAL version based on community-found solution.
import os
import requests
import json
import time
from dotenv import load_dotenv

load_dotenv()

# --- Configuration ---
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
COLLECTION_ID = "686dd0050aa32faae154834b" 
ITEM_ID = "6870713db1baea36ba9858a7"     
SLIDER_SLUG = "slider" 

ASSET_IDS_TO_ADD = [
    "68745cc2c4b182a4223d58d3", "68745cc26b364a51446ba433", "68745cc2803b13db61c85650",
    "68745cc296c46e283900a8de", "68745cc27739b96875de6afe", "68745cc2edcec21fabc80e45",
    "68745cc3efe43a2a4ffc8b2d", "68745cc36b364a51446ba4c8", "68745cc33059d8d9699dbb6f",
    "68745cc33059d8d9699dbb84", "68745cc3b5e239863bba561c", "68745cc396c46e283900a956",
    "68745cc396c46e283900a973", "68745cc396c46e283900a97d", "68745cc46b566364a9cbbf1b",
    "68745cc463fcf76ffdc59224", "68745cc463fcf76ffdc59237", "68745cc463fcf76ffdc59241",
    "68745cc47739b96875de6c35"
]

# ======================= THIS IS THE REAL FIX =======================
# Convert the list of IDs into a single, comma-separated string.
comma_separated_ids = ",".join(ASSET_IDS_TO_ADD)
# ====================================================================

url = f"https://api.webflow.com/v2/collections/{COLLECTION_ID}/items/{ITEM_ID}"
headers = {"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"}

payload = {
    "fieldData": {
        SLIDER_SLUG: comma_separated_ids
    }
}

print("--- Sending Undocumented Comma-Separated String Format ---")
print(f"URL: PATCH {url}")
print(f"Payload: {json.dumps(payload, indent=2)}")
print("-----------------------------------")

try:
    response = requests.patch(url, params={"live": "true"}, json=payload, headers=headers) # Added live=true for good measure
    
    print(f"\n--- Response Received ---")
    print(f"Status Code: {response.status_code}")
    print(f"Response Body: {response.text}")
    print("-------------------------")

    if response.ok and len(response.json().get("fieldData", {}).get(SLIDER_SLUG, [])) > 0:
        print("\n\033[92mSUCCESS: The API accepted the request AND the response shows the slider is populated!\033[0m")
    else:
        print("\n\033[91mFAILURE: The call did not result in a populated slider.\033[0m")

except Exception as e:
    print(f"\nAn exception occurred: {e}")
