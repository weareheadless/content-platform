# -*- coding: utf-8 -*-
"""
Exchange Rate Manager

This utility fetches and caches exchange rates for multiple currencies against a
USD base to minimize API calls. It supports MXN, CAD, and EUR.
"""
import os
import json
import logging
import time
from datetime import datetime, timedelta
import requests

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')

EXCHANGE_RATE_API_KEY = os.getenv("EXCHANGE_RATE_API_KEY")
CACHE_FILE = "data/exchange_rates.json" # Renamed to reflect multiple rates
CACHE_DURATION_HOURS = 24 # Cache for one day

def get_exchange_rate() -> dict | None:
    """
    Retrieves MXN, CAD, and EUR exchange rates against a USD base, using a
    local cache to avoid frequent API calls.

    Returns:
        dict: A dictionary of rates, e.g., {'MXN': 17.5, 'CAD': 1.35, 'EUR': 0.92}.
        None: If rates cannot be fetched or an error occurs.
    """
    # --- Step 1: Check for a recent, valid cache file ---
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, 'r') as f:
                cache_data = json.load(f)
            
            last_updated_str = cache_data.get("last_updated")
            rates = cache_data.get("rates")
            
            # Check if cache is valid and contains all required currencies
            if last_updated_str and rates and all(k in rates for k in ['MXN', 'CAD', 'EUR']):
                last_updated = datetime.fromisoformat(last_updated_str)
                if datetime.now() - last_updated < timedelta(hours=CACHE_DURATION_HOURS):
                    logging.info(f"Using cached exchange rates from {last_updated_str}")
                    return rates
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            logging.warning(f"Could not read or parse cache file '{CACHE_FILE}'. Will fetch new rates. Error: {e}")

    # --- Step 2: If cache is invalid or stale, fetch from API ---
    logging.info("Cached exchange rates are stale or invalid. Fetching new rates from API.")
    
    if not EXCHANGE_RATE_API_KEY:
        logging.error("FATAL: EXCHANGE_RATE_API_KEY environment variable is not set. Cannot fetch exchange rates.")
        return None

    api_url = f"https://v6.exchangerate-api.com/v6/{EXCHANGE_RATE_API_KEY}/latest/USD"
    
    try:
        response = requests.get(api_url, timeout=15)
        response.raise_for_status()
        
        data = response.json()
        
        if data.get("result") == "success":
            all_rates = data.get("conversion_rates", {})
            required_rates = {
                'MXN': all_rates.get('MXN'),
                'CAD': all_rates.get('CAD'),
                'EUR': all_rates.get('EUR')
            }
            
            if all(required_rates.values()):
                # --- Step 3: Update the cache file ---
                cache_content = {
                    "last_updated": datetime.now().isoformat(),
                    "base_code": "USD",
                    "rates": required_rates
                }
                try:
                    with open(CACHE_FILE, 'w') as f:
                        json.dump(cache_content, f, indent=4)
                    logging.info(f"Successfully fetched and cached new exchange rates: {required_rates}")
                    return required_rates
                except IOError as e:
                    logging.error(f"Could not write to cache file '{CACHE_FILE}': {e}")
                    return required_rates
            else:
                logging.error("API response successful, but one or more required rates (MXN, CAD, EUR) were not found.")
                return None
        else:
            error_type = data.get("error-type", "Unknown error")
            logging.error(f"ExchangeRate-API call failed. Error type: {error_type}")
            return None
            
    except requests.exceptions.RequestException as e:
        logging.error(f"Network error while calling ExchangeRate-API: {e}")
        return None
    except json.JSONDecodeError:
        logging.error("Failed to decode JSON response from ExchangeRate-API.")
        return None

if __name__ == '__main__':
    rates = get_exchange_rates()
    if rates:
        print("Successfully retrieved exchange rates:")
        for currency, rate in rates.items():
            print(f"1 USD = {rate} {currency}")
    else:
        print("Failed to retrieve exchange rates.")
