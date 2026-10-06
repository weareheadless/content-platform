# standalone_enricher.py
import os
import re
import json
import logging
import argparse
from typing import List, Dict, Any
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- ORIGINAL SCRIPT FUNCTIONS ---

def apply_human_enrichment_rules(units: List[Dict[str, Any]], rules: List[Dict[str, Any]], overwrite: bool = True) -> List[Dict[str, Any]]:
    if not rules or not units:
        return units
# --- NEW: INJECT MISSING UNITS ---
    # This runs before enrichment to ensure the new units also get enriched if needed.
    for rule in rules:
        if rule.get('rule_type') == 'create_unit':
            new_data = rule.get('set_values', {})
            # Basic validation: ensure it has at least a unit ID
            if new_data.get('unit'):
                # Check if it already exists to prevent duplicates
                exists = any(u.get('unit') == new_data.get('unit') for u in units)
                if not exists:
                    # Initialize with defaults to avoid errors
                    full_unit = {
                        "unit": new_data.get('unit'),
                        "availability": "Available",
                        "property_type": [],
                        "pricing_options": [],
                        "currency": "USD",
                        "bedrooms": 0,
                        "total_m2": 0.0
                    }
                    # Merge the rule data
                    full_unit.update(new_data)
                    units.append(full_unit)
                    logging.info(f"[HITL] Created missing unit '{full_unit.get('unit')}' via rule.")

    mode = "Overwrite" if overwrite else "Enrich-Only"
    logging.info(f"Applying {len(rules)} HITL rules to {len(units)} units in '{mode}' mode...")
    mode = "Overwrite" if overwrite else "Enrich-Only"
    logging.info(f"Applying {len(rules)} HITL rules to {len(units)} units in '{mode}' mode (Layering Strategy)...")

    for unit in units:
        for rule in rules:
            matched_rule = False
            rule_type = rule.get('rule_type')
            
            # --- TYPE 1: MULTI-MATCH (Advanced) ---
            if rule_type == 'multi_match':
                conditions = rule.get('match_conditions', {})
                if conditions:
                    all_conditions_met = True
                    for field, target_val in conditions.items():
                        unit_val = unit.get(field)
                        
                        # FIX: Handle case where DB has ["Condo"] (list) but rule expects "Condo" (str)
                        if isinstance(unit_val, list) and not isinstance(target_val, list):
                            # Check if the target value is INSIDE the unit's list
                            # Normalize to strings for comparison
                            unit_val_strs = [str(x) for x in unit_val]
                            if str(target_val) not in unit_val_strs:
                                all_conditions_met = False
                                break
                            continue # Condition met, move to next field

                        # Standard List vs List or Value vs Value logic
                        if isinstance(target_val, list):
                            if unit_val not in target_val:
                                all_conditions_met = False
                                break
                        elif str(unit_val) != str(target_val):
                            all_conditions_met = False
                            break
                            
                    if all_conditions_met:
                        matched_rule = True

            # --- TYPE 2: STANDARD MATCHES (Legacy/Regex) ---
            else:
                field_to_match = rule.get("match_field", "unit")
                raw_val = unit.get(field_to_match, "")
                
                # FIX: Unwrap list if found (e.g., ["Condo"] -> "Condo")
                if isinstance(raw_val, list):
                    value_to_check = str(raw_val[0]) if raw_val else ""
                else:
                    value_to_check = str(raw_val)
                
                if value_to_check:
                    try:
                        if rule_type == 'prefix' and value_to_check.startswith(rule.get('match_value', '')):
                            matched_rule = True
                        elif rule_type == 'regex' and re.search(rule.get('match_value', ''), value_to_check):
                            matched_rule = True
                        elif rule_type == 'exact' and value_to_check == rule.get('match_value', ''):
                            matched_rule = True
                        elif rule_type == 'range':
                            try:
                                unit_val_num = float(value_to_check)
                                conditions = rule.get('match_value', {})
                                if isinstance(conditions, dict):
                                    if conditions.get('gte') is not None and unit_val_num < conditions['gte']: continue
                                    if conditions.get('lte') is not None and unit_val_num > conditions['lte']: continue
                                    matched_rule = True
                            except ValueError:
                                pass
                    except Exception as e:
                        logging.error(f"Rule Error {rule.get('name')}: {e}")

            # --- APPLY & CONTROL FLOW ---
            if matched_rule:
                set_values = rule.get('set_values', {})
                for field, new_value in set_values.items():
                    if overwrite or unit.get(field) is None:
                        # Only update if the value is actually different
                        # Use loose comparison for floats to avoid false positives (119.88 vs 119.8800001)
                        current = unit.get(field)
                        update_needed = False
                        
                        if current != new_value:
                            update_needed = True
                            # Optional: Extra check for float precision issues
                            if isinstance(current, float) and isinstance(new_value, float):
                                if abs(current - new_value) < 0.001:
                                    update_needed = False

                        if update_needed:
                            unit[field] = new_value
                            logging.info(f"[HITL] Unit '{unit.get('unit')}': Set '{field}' to '{new_value}' via rule '{rule.get('name')}'")
                
                # If rule is "Specific" (continue_on_match=True), we KEEP GOING.
                # If rule is "General" (default), we BREAK/STOP.
                if not rule.get('continue_on_match', False):
                    break
                    
    return units


def deduplicate_and_merge_units(units: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not units:
        return []
    
    logging.info(f"Starting deduplication on {len(units)} units using Composite Keys (ID + Location)...")
    consolidated_units = {}
    duplicates_found = 0

    for unit_to_process in units:
        unit_id = str(unit_to_process.get("unit", "")).strip()
        if not unit_id:
            continue

        # --- CRITICAL FIX: COMPOSITE KEY GENERATION ---
        # 1. Get the location context (Building, Location, or generic 'noloc')
        raw_loc = unit_to_process.get("location") or unit_to_process.get("building") or "noloc"
        
        # 2. Normalize the location string to handle minor differences (e.g., "Torre A" vs "Torre A ")
        #    - Lowercase
        #    - Remove punctuation/spaces for the key
        normalization_trans = str.maketrans('', '', ' -.,')
        clean_loc = str(raw_loc).lower().translate(normalization_trans)
        clean_id = str(unit_id).lower().translate(normalization_trans)
        
        # 3. Create the unique key: e.g., "101_torrea"
        composite_key = f"{clean_id}_{clean_loc}"
        # --------------------------------------------------

        if composite_key not in consolidated_units:
            consolidated_units[composite_key] = unit_to_process
        else:
            duplicates_found += 1
            base_unit = consolidated_units[composite_key]
            duplicate_unit = unit_to_process
            
            # Only log if we are actually merging data, to reduce noise
            logging.info(f"Found TRUE duplicate for '{unit_id}' in '{raw_loc}'. Merging...")

            for key, value in duplicate_unit.items():
                # Only fill empty fields in the base unit
                if (base_unit.get(key) is None or base_unit.get(key) == "") and value is not None:
                    logging.info(f"  -> Merged field '{key}': set to '{value}'")
                    base_unit[key] = value

    if duplicates_found > 0:
        logging.info(f"Deduplication complete. Merged and removed {duplicates_found} duplicate units.")
    else:
        logging.info("Deduplication complete. No duplicate units found.")
    
    return list(consolidated_units.values())


def get_exchange_rates_from_file(file_path: str) -> Dict[str, float]:
    logging.info(f"Attempting to load exchange rates from {file_path}...")
    rates = {}
    try:
        with open(file_path, 'r') as f:
            data = json.load(f).get("rates", {})

        required_currencies = ["MXN", "CAD", "EUR"]
        for currency in required_currencies:
            rate = data.get(currency)
            if rate and isinstance(rate, (int, float)) and rate > 0:
                rates[f"USD_TO_{currency}"] = float(rate)
            else:
                logging.warning(f"Rate for '{currency}' not found or invalid in {file_path}.")

        if 'USD_TO_MXN' in rates:
            rates['MXN_TO_USD'] = 1 / rates['USD_TO_MXN']
            logging.info(f"  - Calculated MXN to USD: {rates['MXN_TO_USD']:.6f}")

        return rates

    except Exception as e:
        logging.error(f"Error loading exchange rates: {e}")
        return {}

def format_price_range(min_price: float, max_price: float, currency_code: str) -> str:
    try:
        formatted_min = f"{int(min_price):,}"
        formatted_max = f"{int(max_price):,}"
    except (ValueError, TypeError):
        return ""

    symbols = {"USD": "$", "MXN": "$", "CAD": "$", "EUR": "€"}
    symbol = symbols.get(currency_code, "")

    if formatted_min == formatted_max:
        return f"From {symbol}{formatted_min} {currency_code}"
    else:
        return f"{symbol}{formatted_min} - {symbol}{formatted_max} {currency_code}"



def calculate_summary_from_available_units(units: List[Dict[str, Any]], rates: Dict[str, float]) -> Dict[str, Any]:
    logging.info("Calculating comprehensive summary data from available units...")

    # 1. Calculate Counts immediately
    total_units_count = len(units)
    # Filter for available units
    available_units = [u for u in units if str(u.get("availability", "")).lower().strip() == "available"]
    total_available_count = len(available_units)

    logging.info(f"Found {total_available_count} available units out of {total_units_count} total.")

    # 2. Initialize summary with the counts
    summary = {
        "total_units": total_units_count,
        "total_units_available": total_available_count
    }

    # 3. Handle case with no availability
    if not available_units:
        logging.warning("No 'Available' units found. Returning counts only.")
        # We return the counts so the DB updates to 0 available if necessary
        return summary

    bedroom_counts = set()
    found_property_types = set() 
    all_prices_in_usd = []
    valid_sizes_m2 = []
    SQFT_TO_M2 = 0.092903

    mxn_to_usd_rate = rates.get('MXN_TO_USD')

    for unit in available_units:
        # --- 1. Bedrooms ---
        bedrooms_val = unit.get("bedrooms")
        if bedrooms_val is not None:
            try:
                b_float = float(bedrooms_val)
                bedroom_counts.add(b_float)
            except ValueError:
                logging.warning(f"Unit {unit.get('unit')} has invalid bedroom value: {bedrooms_val}")

        # --- 2. Property Type ---
        p_type = unit.get("property_type")
        if p_type and isinstance(p_type, str):
            clean_type = p_type.strip()
            if clean_type:
                found_property_types.add(clean_type)

        # --- 3. Prices ---
        unit_currency = str(unit.get("currency", "")).upper().strip()
        for plan in unit.get("pricing_options", []):
            price = plan.get("price")
            if price is None or not isinstance(price, (int, float)):
                continue

            if unit_currency == "MXN":
                if mxn_to_usd_rate:
                    all_prices_in_usd.append(price * mxn_to_usd_rate)
            elif unit_currency == "USD":
                all_prices_in_usd.append(price)

        # --- 4. Surface Area ---
        m2 = unit.get("total_m2")
        sqft = unit.get("total_sqft")

        final_m2 = 0.0
        if m2 is not None and isinstance(m2, (int, float)) and m2 > 0:
            final_m2 = float(m2)
        elif sqft is not None and isinstance(sqft, (int, float)) and sqft > 0:
            final_m2 = float(sqft) * SQFT_TO_M2

        if final_m2 > 0:
            valid_sizes_m2.append(final_m2)

    # Convert sets to sorted lists and update the summary dict
    final_bedrooms = sorted(list(bedroom_counts)) if bedroom_counts else None
    final_property_types = sorted(list(found_property_types)) if found_property_types else []

    summary["bedrooms"] = final_bedrooms
    summary["available_property_types"] = final_property_types

    if valid_sizes_m2:
        summary["size_m2_min"] = round(min(valid_sizes_m2), 2)
        summary["size_m2_max"] = round(max(valid_sizes_m2), 2)

    if not all_prices_in_usd:
        # Return summary so far (counts + beds/types) even if prices are missing
        return summary

    # --- PRICE CALCULATION DEBUG ---
    logging.info(f"--- PRICE CALCULATION DEBUG ---")
    logging.info(f"Found {len(all_prices_in_usd)} prices in USD (converted): {all_prices_in_usd}")
    # ---------------------------------

    min_price_usd = min(all_prices_in_usd)
    max_price_usd = max(all_prices_in_usd)

    summary["default_price_min"] = round(min_price_usd, 2)
    summary["default_price_max"] = round(max_price_usd, 2)

    price_map = {"usd": {"min": min_price_usd, "max": max_price_usd}}
    if rates.get("USD_TO_MXN"): price_map["mxn"] = {"min": min_price_usd * rates["USD_TO_MXN"], "max": max_price_usd * rates["USD_TO_MXN"]}
    if rates.get("USD_TO_CAD"): price_map["cad"] = {"min": min_price_usd * rates["USD_TO_CAD"], "max": max_price_usd * rates["USD_TO_CAD"]}
    if rates.get("USD_TO_EUR"): price_map["eur"] = {"min": min_price_usd * rates["USD_TO_EUR"], "max": max_price_usd * rates["USD_TO_EUR"]}

    for currency, price_data in price_map.items():
        min_p, max_p = price_data["min"], price_data["max"]
        summary[f"q_price_{currency}_min"] = round(min_p, 2)
        summary[f"q_price_{currency}_max"] = round(max_p, 2)
        summary[f"price_{currency}_min"] = round(min_p, 2)
        summary[f"price_{currency}_max"] = round(max_p, 2)
        summary[f"price_{currency}_range_display"] = format_price_range(min_p, max_p, currency.upper())

    return summary



def main():
    parser = argparse.ArgumentParser(description="Enrich, correct, and deduplicate unit data in Qdrant.")
    parser.add_argument("-d", "--development-name", required=True, help="The 'development_name' of the record to update.")
    parser.add_argument("--enrich-only", action="store_true", help="Run in enrich-only mode.")
    args = parser.parse_args()

    exchange_rate_file = "data/exchange_rates.json"
    exchange_rates = get_exchange_rates_from_file(exchange_rate_file)
    if not exchange_rates:
        logging.critical("Could not load exchange rates. Exiting.")
        return

    QDRANT_URL, QDRANT_API_KEY = os.getenv("QDRANT_URL"), os.getenv("QDRANT_API_KEY")
    QDRANT_COLLECTION = "seo_optimized_listings"

    if not all([QDRANT_URL, QDRANT_API_KEY]):
        logging.critical("Error: QDRANT_URL and QDRANT_API_KEY must be set.")
        return

    try:
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)
        points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION,
            scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development_name))]),
            limit=1, 
            with_payload=True
        )
        
        if not points:
            logging.error(f"Could not find a record for '{args.development_name}'.")
            return
            
        point = points[0]
        payload = point.payload
        logging.info(f"Successfully fetched record with ID: {point.id}")

    except Exception as e:
        logging.critical(f"Critical error fetching from Qdrant: {e}")
        return

    # --- PROCESS RECORD ---
    units_to_process = payload.get("unit_prices", [])
    rules_to_apply = payload.get("human_enrichment_rules", [])
    
    
# --- REPLACEMENT BLOCK START ---
    # Default "Smart Fill" Rules for Studios
    # These use multi_match to ensure we only set bedrooms to 0 if the field is currently missing (None).
    smart_studio_rules = [
        {
            "name": "Default: Smart Fill 'Estudio' -> 0 Beds", 
            "rule_type": "multi_match", 
            "match_conditions": {"property_type": "Estudio", "bedrooms": None},
            "set_values": {"bedrooms": 0.0},
            "continue_on_match": True
        },
        {
            "name": "Default: Smart Fill 'Studio' -> 0 Beds", 
            "rule_type": "multi_match", 
            "match_conditions": {"property_type": "Studio", "bedrooms": None},
            "set_values": {"bedrooms": 0.0},
            "continue_on_match": True
        },
        {
             "name": "Default: Smart Fill 'estudio' (lowercase) -> 0 Beds", 
             "rule_type": "multi_match", 
             "match_conditions": {"property_type": "estudio", "bedrooms": None},
             "set_values": {"bedrooms": 0.0},
             "continue_on_match": True
        }
    ]

    # Add these default rules only if they (or rules with the same names) don't already exist
    existing_rule_names = {rule.get("name") for rule in rules_to_apply}
    for default_rule in smart_studio_rules:
        if default_rule["name"] not in existing_rule_names:
            rules_to_apply.append(default_rule)
    # --- REPLACEMENT BLOCK END ---



    if not rules_to_apply and not units_to_process:
        logging.warning(f"Record is missing rules and units. Skipping.")
        return
    
    original_units_json = json.dumps(sorted(units_to_process, key=lambda x: x.get('unit', '')), sort_keys=True)
    original_rules_json = json.dumps(sorted(payload.get("human_enrichment_rules", []), key=lambda x: x.get('name', '')), sort_keys=True)
    
    overwrite_mode_enabled = not args.enrich_only
    enriched_units = apply_human_enrichment_rules(units_to_process, rules_to_apply, overwrite=overwrite_mode_enabled)
    final_units = deduplicate_and_merge_units(enriched_units)
    
    summary_data = calculate_summary_from_available_units(final_units, exchange_rates)
    
    final_units_json = json.dumps(sorted(final_units, key=lambda x: x.get('unit', '')), sort_keys=True)
    final_rules_json = json.dumps(sorted(rules_to_apply, key=lambda x: x.get('name', '')), sort_keys=True)

    payload_to_update = {}
    
    if original_units_json != final_units_json:
        payload_to_update["unit_prices"] = final_units
    
    if original_rules_json != final_rules_json:
        payload_to_update["human_enrichment_rules"] = rules_to_apply
    

    for key, new_value in summary_data.items():
        if new_value is None and payload.get(key) is None:
            continue 
        
        # Check both bedrooms and property_types as lists (ignoring order)
        if key in ["bedrooms", "available_property_types"]:
            old_value = payload.get(key, [])
            # Ensure we compare sorted lists to avoid useless updates if order changes
            if sorted(new_value or []) != sorted(old_value or []):
                payload_to_update[key] = new_value

        # --- DEBUG: EXPLICIT CHECK FOR USD DISPLAY RANGE ---
        elif key == "price_usd_range_display":
            old_val = payload.get(key)
            if new_value != old_val:
                logging.info(f"[UPDATE CHECK] {key} mismatch detected:")
                logging.info(f"   DB Value:   '{old_val}'")
                logging.info(f"   Calc Value: '{new_value}'")
                payload_to_update[key] = new_value
            else:
                logging.info(f"[UPDATE CHECK] {key} matches DB ('{old_val}'). No update needed.")
        # ---------------------------------------------------

        elif new_value != payload.get(key):
            payload_to_update[key] = new_value

    if not payload_to_update:
        logging.info(f"Record {point.id}: No changes needed.")
    else:
        logging.info(f"Record {point.id}: Changes detected.")
        for k, v in payload_to_update.items():
            # Filter updated to include price_ fields so you can see them in logs
             if (k.startswith("default_price") or 
                 k.startswith("q_price") or 
                 k.startswith("price_") or 
                 k.startswith("size_m2")):
                 logging.info(f"  -> Will update '{k}' to: {v}")

        try:
            client.set_payload(
                collection_name=QDRANT_COLLECTION,
                payload=payload_to_update,
                points=[point.id],
                wait=True
            )
            logging.info(f"Successfully updated payload for ID: {point.id}.")
            
            # --- VERIFICATION STEP ---
            logging.info("--- VERIFYING UPDATE IN DB ---")
            verification_points, _ = client.scroll(
                collection_name=QDRANT_COLLECTION,
                scroll_filter=models.Filter(must=[models.HasIdCondition(has_id=[point.id])]),
                limit=1,
                with_payload=True
            )
            if verification_points:
                vp = verification_points[0].payload
                logging.info(f"DB Verification - default_price_min:       {vp.get('default_price_min')}")
                logging.info(f"DB Verification - price_usd_range_display: {vp.get('price_usd_range_display')}")
                logging.info(f"DB Verification - size_m2_min:             {vp.get('size_m2_min')}")
            else:
                logging.error("Verification failed: Could not retrieve record after update.")

        except Exception as e:
            logging.error(f"Failed to update record {point.id}: {e}")

if __name__ == '__main__':
    main()
