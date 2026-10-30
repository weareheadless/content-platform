# --- START OF FILE geospatial_agent.py ---

"""
Adaptive Geospatial Intelligence Agent for Real Estate

Version: 2.2.0 (Cost Optimization Engine Update)

This module contains all logic related to interacting with the Google Maps/Places
API. It functions as a self-contained system for:
1.  Performing cost-effective, high-efficiency geocoding.
2.  Discovering relevant points of interest (POIs) using "Field Masks" to
    reduce API costs.
3.  Leveraging a persistent, 90-day cache for all API calls, including
    "Nearby Search," to eliminate redundant requests.
4.  Curating POIs based on hyper-local significance.
5.  Enriching the final, curated POI list with travel times.
6.  Generating the final creative HTML for the neighborhood section.
"""

import logging
import os
import requests
import re
import math
import urllib.parse
import json
from dotenv import load_dotenv

from lib.llm_utils import call_llm_with_retry
from lib.shared_quota import GeminiVisionQuotaManager, BaseQuotaManager
from lib.prompts import (
    prompt_analyze_local_vibe_and_suggest_keywords,
    prompt_create_location_narrative_html,
    prompt_select_hyperlocal_pois
)


load_dotenv()

# --- Google API Configuration ---
GOOGLE_GEOCODING_API_KEY = os.getenv("GOOGLE_GEOCODING_API_KEY")
GOOGLE_GEOCODING_API_URL = "https://maps.googleapis.com/maps/api/geocode/json"
GOOGLE_PLACES_API_URL = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
GOOGLE_PLACE_DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"
GOOGLE_DISTANCE_MATRIX_URL = "https://maps.googleapis.com/maps/api/distancematrix/json"
TOGETHER_LLM_MODEL = os.getenv("TOGETHER_LLM_MODEL", "deepseek/deepseek-v4.1-flash-1017")

# Keep one Places Text Search per phase. Google treats a long OR-joined string
# as one literal query; a compact space-separated query returns a better mix
# without adding API calls for the ~100-development catalog.
DOORSTEP_RADIUS_KM = 1.0
NEIGHBORHOOD_RADIUS_KM = 3.0
DOORSTEP_QUERY = "restaurant cafe bakery bar"
NEIGHBORHOOD_QUERY = "supermarket spa gym park cenote restaurant cafe bar"
# One conditional fallback keeps a nature POI in the section when the compact
# neighborhood query is ranked entirely toward food/fitness. It is only called
# when the first neighborhood result has no park/cenote/beach.
NATURE_QUERY = "park"
NATURE_POI_TYPES = {"park", "cenote", "beach", "tourist_attraction", "natural_feature"}
EXCLUDED_POI_TYPES = {
    "lodging", "real_estate_agency", "travel_agency", "storage", "car_rental",
}


# --- Low-Level API Functions ---
def haversine_distance(lat1, lon1, lat2, lon2):
    """
    Calculate the great-circle distance between two points on the earth 
    (specified in decimal degrees), returns the distance in kilometers.
    """
    R = 6371  # Radius of the Earth in kilometers
    
    lat1_rad = math.radians(lat1)
    lon1_rad = math.radians(lon1)
    lat2_rad = math.radians(lat2)
    lon2_rad = math.radians(lon2)
    
    dlon = lon2_rad - lon1_rad
    dlat = lat2_rad - lat1_rad
    
    a = math.sin(dlat / 2)**2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    
    distance = R * c
    return distance

def _cached_google_api_request(cache_key: str, url: str, params: dict, api_cache: dict, quota_manager: BaseQuotaManager) -> dict | None:
    if cache_key in api_cache:
        logging.info(f"CACHE HIT: Using cached result for '{cache_key}'")
        return api_cache[cache_key]
    logging.info(f"CACHE MISS: Making API call for '{cache_key}'")
    try:
        quota_manager.record_call()
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        data = response.json()
        if data.get("status") in ["OK", "ZERO_RESULTS"]:
            api_cache[cache_key] = data
            return data
        else:
            logging.error(f"Google API error for key '{cache_key}': {data.get('status')} - {data.get('error_message', 'No message')}")
            return None
    except requests.exceptions.RequestException as e:
        logging.error(f"Network error on Google API request for '{cache_key}': {e}")
        return None



def get_coords_from_Maps_url(url: str) -> tuple[float, float] | None:
    """
    Extracts latitude and longitude from various Google Maps URL formats,
    prioritizing the precise '!3d' pin location over the '@' map view.
    """
    if not url: return None
    
    final_url = url
    try:
        if "goo.gl/maps" in url or "maps.app.goo.gl" in url:
            try:
                response = requests.head(url, allow_redirects=True, timeout=10)
                final_url = response.url if response.status_code == 200 and response.url else response.headers.get('Location', url)
            except requests.exceptions.RequestException as e:
                logging.warning(f"Error expanding short URL {url}: {e}")
    except Exception:
        pass

    # --- NEW ROBUST PARSING LOGIC ---
    # PRIORITY 1: Look for the precise '!3d'/'!4d' pin location format first.
    # This is the most accurate and is found in complex "Share" URLs.
    data_match_lat = re.search(r'!3d(-?\d+\.\d+)', final_url)
    data_match_lng = re.search(r'!4d(-?\d+\.\d+)', final_url)

    if data_match_lat and data_match_lng:
        lat = float(data_match_lat.group(1))
        lng = float(data_match_lng.group(1))
        logging.info(f"SUCCESS (Priority): Extracted precise pin coordinates ({lat}, {lng}) from data block.")
        return lat, lng

    # PRIORITY 2: Fallback to the simpler '@lat,lng' map view format.
    # This works for basic URLs or when the data block is absent.
    match = re.search(r"@(-?\d+\.?\d*),(-?\d+\.?\d*)", final_url)
    if match:
        lat = float(match.group(1))
        lng = float(match.group(2))
        logging.info(f"SUCCESS (Fallback): Extracted map view coordinates ({lat}, {lng}).")
        return lat, lng
        
    logging.warning(f"Could not find any known coordinate format in URL: {final_url}")
    return None


def geocode_address(address: str, quota_manager: BaseQuotaManager, api_cache: dict) -> dict | None:
    """
    Performs a Google Geocoding API call and parses the response to extract
    a detailed breakdown of address components, coordinates, and the formatted address.
    """
    if not GOOGLE_GEOCODING_API_KEY or not address:
        logging.warning("Geocode address called with no API key or address.")
        return None

    params = {"address": address, "key": GOOGLE_GEOCODING_API_KEY}
    cache_key = f"geocode_{address}"
    data = _cached_google_api_request(cache_key, GOOGLE_GEOCODING_API_URL, params, api_cache, quota_manager)

    if not data or data.get("status") != "OK" or not data.get("results"):
        logging.warning(f"Geocoding API returned no valid results for address: '{address}'")
        return None

    try:
        result = data["results"][0]
        location = result["geometry"]["location"]
        coords = (location["lat"], location["lng"])
        formatted_address = result.get("formatted_address")

        # --- Comprehensive component parsing ---
        parsed_components = {}
        # Mapping from Google's type to our desired key name
        type_mapping = {
            "street_number": "street_number",
            "route": "route",
            "locality": "locality",
            "administrative_area_level_1": "administrative_area_level_1",
            "administrative_area_level_2": "administrative_area_level_2",
            "country": "country",
            "postal_code": "postal_code",
            "neighborhood": "neighborhood",
        }

        for component in result.get("address_components", []):
            # Find the first and most specific type that matches our mapping
            for component_type in component.get("types", []):
                if component_type in type_mapping:
                    key = type_mapping[component_type]
                    # Store the long name for the component
                    parsed_components[key] = component.get("long_name")
                    break # Move to the next component once we've found a match

        return {
            "coordinates": coords,
            "formatted_address": formatted_address,
            "address_components": parsed_components
        }
    except (KeyError, IndexError) as e:
        logging.error(f"Error parsing geocoding response for '{address}': {e}")
        return None


def get_complete_address(address_input: str, quota_manager: BaseQuotaManager, api_cache: dict) -> dict | None:
    """
    [REFACTORED]
    Takes an address string, geocodes it, and returns a single, canonical,
    structured dictionary containing all necessary address information. This avoids
    repeated JSON parsing and string manipulation in downstream functions.

    Returns:
        A dictionary containing structured address data, or None if geocoding fails.
        Example Return Object:
        {
            "formatted_address": "123 Main St, Anytown, USA",
            "coordinates": (34.0522, -118.2437),
            "coordinates_string": "34.0522,-118.2437",
            "components": {"locality": "Anytown", "route": "Main St", ...},
            "schema_org_postal_address": {"@type": "PostalAddress", "streetAddress": "123 Main St", ...}
        }
    """
    geocoding_result = geocode_address(address_input, quota_manager, api_cache)

    # If the underlying geocoding fails, return None to signal failure.
    if not geocoding_result:
        logging.warning(f"Could not process address for input: '{address_input}'. Returning None.")
        return None

    # --- Extract core data from the result ---
    components = geocoding_result.get("address_components", {})
    coords = geocoding_result.get("coordinates")
    street_address = f"{components.get('street_number', '')} {components.get('route', '')}".strip()

    # --- 1. Create the Schema.org PostalAddress DICTIONARY ---
    # This is created once and stored as a clean dictionary, ready for direct use.
    postal_address_for_schema = {
        "@type": "PostalAddress",
        "streetAddress": street_address if street_address else None,
        "addressLocality": components.get("locality"),
        "addressRegion": components.get("administrative_area_level_1"),
        "postalCode": components.get("postal_code"),
        "addressCountry": components.get("country")
    }
    
    # Clean the dictionary of any keys where the value is None or empty.
    cleaned_postal_address_for_schema = {k: v for k, v in postal_address_for_schema.items() if v}

    # --- 2. Assemble the single, canonical return object ---
    final_output = {
        "formatted_address": geocoding_result.get("formatted_address", ""),
        "coordinates": coords,
        "coordinates_string": f"{coords[0]},{coords[1]}" if coords else "",
        "components": components, # The full, raw component dictionary for internal use
        "schema_org_postal_address": cleaned_postal_address_for_schema # The ready-to-use dict for JSON-LD
    }

    logging.info(f"Successfully processed and structured address for '{address_input}'.")
    return final_output



# --- DEPRECATED FUNCTIONS (kept for compatibility) ---
def get_coords_from_places_api(query: str, quota_manager: BaseQuotaManager, api_cache: dict) -> tuple[float, float] | None:
    logging.warning("DEPRECATED: get_coords_from_places_api was called. Consider switching to geocode_address.")
    if not GOOGLE_GEOCODING_API_KEY or not query: return None
    find_place_url = "https://maps.googleapis.com/maps/api/place/findplacefromtext/json"
    find_params = {"input": query, "inputtype": "textquery", "fields": "place_id,name", "key": GOOGLE_GEOCODING_API_KEY}
    find_cache_key = f"findplace_{query}"
    find_response = _cached_google_api_request(find_cache_key, find_place_url, find_params, api_cache, quota_manager)
    if find_response and find_response.get("candidates"):
        place_id = find_response["candidates"][0]["place_id"]
        details_params = {"place_id": place_id, "fields": "geometry", "key": GOOGLE_GEOCODING_API_KEY}
        details_cache_key = f"details_{place_id}"
        details_response = _cached_google_api_request(details_cache_key, GOOGLE_PLACE_DETAILS_URL, details_params, api_cache, quota_manager)
        if details_response and details_response.get("result", {}).get("geometry"):
            location = details_response["result"]["geometry"]["location"]
            return location["lat"], location["lng"]
    logging.warning(f"Places API 'Find Place' could not find a match for '{query}'.")
    return None

def get_address_from_coords(lat: float, lng: float, api_key: str, quota_manager: BaseQuotaManager, api_cache: dict) -> dict:
    logging.warning("DEPRECATED: get_address_from_coords was called. This logic is now part of geocode_address.")
    if not api_key: return {}
    latlng_str = f"{lat},{lng}"
    params = {"latlng": latlng_str, "key": api_key, "result_type": "neighborhood|sublocality_level_1|locality"}
    cache_key = f"reverse_geocode_{latlng_str}"
    data = _cached_google_api_request(cache_key, GOOGLE_GEOCODING_API_URL, params, api_cache, quota_manager)
    address_parts = {"neighborhood": None, "sublocality": None, "locality": None}
    if data and data.get("results"):
        results = data["results"]
        for r in results:
            if not address_parts["neighborhood"] and 'neighborhood' in r['types']:
                address_parts["neighborhood"] = r.get('formatted_address')
            if not address_parts["sublocality"] and 'sublocality' in r['types']:
                address_parts["sublocality"] = r.get('formatted_address')
            if not address_parts["locality"] and 'locality' in r['types']:
                 address_parts["locality"] = r.get('formatted_address')
    return address_parts

def _find_nearby_places_by_keyword(latitude: float, longitude: float, keyword: str, radius: int, api_key: str, quota_manager: BaseQuotaManager, api_cache: dict) -> list:
    if not api_key: return []
    location_str = f"{latitude},{longitude}"
    
    # --- COST OPTIMIZATION 1: Field Mask ---
    # By specifying only the fields we actually use (place_id, name, types, rating,
    # and user_ratings_total), we avoid paying for more expensive data SKUs.
    fields_to_request = "place_id,name,types,rating,user_ratings_total"
    
    params = {
        "location": location_str, 
        "radius": radius, 
        "keyword": keyword, 
        "key": api_key,
        "fields": fields_to_request # This is the field mask
    }
    
    # --- COST OPTIMIZATION 2: Persistent Caching ---
    # The cache key now includes all parameters. Since `api_cache` is a persistent
    # disk cache, if this exact search is performed again within 90 days, the result
    # will be served from disk, avoiding a new API call entirely.
    cache_key = f"nearby_keyword_{keyword}_{radius}_{location_str}_{fields_to_request}"
    
    data = _cached_google_api_request(cache_key, GOOGLE_PLACES_API_URL, params, api_cache, quota_manager)
    return data.get("results", []) if data else []


def get_batch_travel_times(origin_coords: tuple[float, float], place_ids: list[str], api_key: str, quota_manager: BaseQuotaManager, api_cache: dict, mode: str = "driving") -> dict[str, str]:
    """
    Calculates travel times from an origin to multiple destinations.
    
    V2.2 Update: The returned duration string is now explicit, e.g., "9 min drive"
    or "5 min walk", to prevent AI hallucination in the final narrative.
    """
    if not all([origin_coords, place_ids, api_key]): return {}
    
    origin_str = f"{origin_coords[0]},{origin_coords[1]}"
    destinations_str = "|".join([f"place_id:{pid}" for pid in place_ids])
    
    params = {
        "origins": origin_str, 
        "destinations": destinations_str, 
        "key": api_key,
        "mode": mode
    }

    cache_key = f"distancematrix_batch_{mode}_{origin_str}_{','.join(sorted(place_ids))}"
    data = _cached_google_api_request(cache_key, GOOGLE_DISTANCE_MATRIX_URL, params, api_cache, quota_manager)
    
    results_map = {}
    if data and data.get("rows") and data["rows"][0]["elements"]:
        elements = data["rows"][0]["elements"]
        for i, element in enumerate(elements):
            if element.get("status") == "OK":
                place_id = place_ids[i]
                duration_text = element.get("duration", {}).get("text", "N/A")

                # --- CRITICAL FIX: Make the output string unambiguous ---
                if duration_text != "N/A":
                    # Shorten "minutes" to "min" for cleaner output
                    short_text = duration_text.replace(" minutes", " min").replace(" minute", " min")
                    
                    # Append the travel mode explicitly
                    results_map[place_id] = f"{short_text} {mode}"
                else:
                    results_map[place_id] = "N/A"
    return results_map

# --- High-Level Agent & Content Generation ---

def _find_nearby_places_by_text_query(latitude: float, longitude: float, text_query: str, radius: int, api_key: str, quota_manager: BaseQuotaManager, api_cache: dict) -> list:
    """
    Performs a single, consolidated search using the Google Places Text Search API.
    This is more cost-effective than making multiple "Nearby Search" calls for each keyword.
    """
    if not api_key: return []
    location_str = f"{latitude},{longitude}"
    
    # Use the Text Search endpoint, which is optimized for complex text queries.
    TEXT_SEARCH_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
    
    params = {
        "query": text_query,
        "location": location_str, 
        "radius": radius, 
        "key": api_key,
    }
    
    # NOTE: The standard Text Search API does not support "fields" (field masks) like Nearby Search.
    # The cost trade-off is still highly favorable because we are drastically reducing the number of API calls.
    # A single Text Search call is significantly cheaper than 5-10 Nearby Search calls.
    
    # The cache key must be unique to this function and its parameters.
    cache_key = f"textsearch_{text_query}_{radius}_{location_str}"
    
    data = _cached_google_api_request(cache_key, TEXT_SEARCH_URL, params, api_cache, quota_manager)
    
    # Text Search returns results in the same format as Nearby Search.
    return data.get("results", []) if data else []


def _calculate_poi_score(place: dict, center_lat: float, center_lng: float) -> float:
    """
    Calculates a weighted relevance score for a POI.
    V3 - Caps popularity to prevent mega-stores from dominating.
    """
    # --- Parameters ---
    PROXIMITY_WEIGHT = 15.0 # Increased weight for proximity
    POPULARITY_WEIGHT = 1.0
    TYPE_WEIGHT = 5.0

    # --- Type Relevance Score ---
    POI_TYPE_SCORES = {
        "cafe": 1.0, "restaurant": 1.0, "bakery": 1.0, "park": 0.9,
        "tourist_attraction": 0.9, "bar": 0.8, "art_gallery": 0.8,
        "supermarket": 0.5, "gym": 0.6, "spa": 0.6, "store": 0.4, "pharmacy": 0.4,
        "lodging": -0.5, "real_estate_agency": -1.0, "photography_store": -1.0,
    }
    place_types = place.get('types', [])
    type_score = 0.0
    for t in place_types:
        if t in POI_TYPE_SCORES:
            type_score = max(type_score, POI_TYPE_SCORES[t])
            
    # --- Proximity Score (Exponential Decay) ---
    distance_km = haversine_distance(center_lat, center_lng, place['geometry']['location']['lat'], place['geometry']['location']['lng'])
    proximity_score = math.exp(-distance_km * 2) # Make decay steeper

    # --- Popularity Score (Capped & Logarithmic) ---
    review_count = min(place.get('user_ratings_total', 0), 500)
    popularity_score = math.log(review_count + 1) if review_count > 0 else 0

    final_score = (PROXIMITY_WEIGHT * proximity_score) + \
                  (POPULARITY_WEIGHT * popularity_score) + \
                  (TYPE_WEIGHT * type_score)
    return final_score


def _is_excluded_poi(place: dict) -> bool:
    place_types = {str(value).casefold() for value in (place.get("types") or [])}
    return bool(place_types & EXCLUDED_POI_TYPES)


def run_geospatial_agent_v2(property_coords: tuple[float, float], api_key: str, quota_manager: BaseQuotaManager, api_cache: dict) -> dict:
    """
    REVISED V3.4 - Hyper-Local First Discovery Agent
    This definitive version uses a two-phase, prioritized search. It first
    conducts a dedicated, tight-radius search to secure "Doorstep" gems.
    Only then does it perform a wider search for "Neighborhood" context,
    guaranteeing that hyper-local, walkable POIs are always found and featured.
    """
    logging.warning("--- Running Geospatial Agent v3.4 (Hyper-Local First Discovery) ---")
    lat, lng = property_coords
    
    curated_doorstep_pois = []
    curated_neighborhood_pois = []
    
    # --- Phase 1: Secure the "Doorstep Experience" (Non-Negotiable) ---
    logging.info("Phase 1: Dedicated search for hyper-local 'Doorstep' gems.")
    doorstep_candidates = []
    doorstep_place_ids = set()

    places_found_doorstep = _find_nearby_places_by_text_query(
        lat, lng, DOORSTEP_QUERY, int(DOORSTEP_RADIUS_KM * 1000),
        api_key, quota_manager, api_cache,
    )

    for place in places_found_doorstep:
        place_id = place.get('place_id')
        if place_id in doorstep_place_ids or _is_excluded_poi(place):
            continue

        place_loc = place.get('geometry', {}).get('location', {})
        if 'lat' in place_loc and 'lng' in place_loc:
            distance_km = haversine_distance(lat, lng, place_loc['lat'], place_loc['lng'])
            if distance_km <= DOORSTEP_RADIUS_KM and place.get('rating', 0) >= 4.0 and place.get('user_ratings_total', 0) >= 10:
                place['relevance_score'] = _calculate_poi_score(place, lat, lng)
                doorstep_candidates.append(place)
                doorstep_place_ids.add(place_id)
                
    # Curate the best 5 doorstep places
    curated_doorstep_pois = sorted(doorstep_candidates, key=lambda p: p.get('relevance_score', 0), reverse=True)[:5]
    logging.info(f"Secured {len(curated_doorstep_pois)} Doorstep POIs.")


    # --- Phase 2: Find "Neighborhood" Context ---
    logging.info("Phase 2: Wider search for 'Neighborhood' context.")
    neighborhood_candidates = []
    # Exclude IDs we already found to avoid duplication
    processed_place_ids = set(p['place_id'] for p in curated_doorstep_pois)

    places_found_neighborhood = _find_nearby_places_by_text_query(
        lat, lng, NEIGHBORHOOD_QUERY, int(NEIGHBORHOOD_RADIUS_KM * 1000),
        api_key, quota_manager, api_cache,
    )

    def collect_neighborhood_candidates(places):
        for place in places:
            place_id = place.get('place_id')
            if place_id in processed_place_ids or _is_excluded_poi(place):
                continue

            place_loc = place.get('geometry', {}).get('location', {})
            if 'lat' in place_loc and 'lng' in place_loc:
                distance_km = haversine_distance(lat, lng, place_loc['lat'], place_loc['lng'])
                if distance_km <= NEIGHBORHOOD_RADIUS_KM and place.get('rating', 0) >= 4.2 and place.get('user_ratings_total', 0) >= 50:
                    place['relevance_score'] = _calculate_poi_score(place, lat, lng)
                    neighborhood_candidates.append(place)
                    processed_place_ids.add(place_id)

    collect_neighborhood_candidates(places_found_neighborhood)

    has_nature = any(
        NATURE_POI_TYPES.intersection(
            {str(value).casefold() for value in (place.get('types') or [])},
        )
        for place in neighborhood_candidates
    )
    if not has_nature:
        logging.info("No park/cenote/beach in the base neighborhood result; adding one nature search.")
        places_found_nature = _find_nearby_places_by_text_query(
            lat, lng, NATURE_QUERY, int(NEIGHBORHOOD_RADIUS_KM * 1000),
            api_key, quota_manager, api_cache,
        )
        collect_neighborhood_candidates(places_found_nature)

    # Curate the best neighborhood places to fill the remaining slots
    remaining_slots = max(0, 10 - len(curated_doorstep_pois))
    curated_neighborhood_pois = sorted(neighborhood_candidates, key=lambda p: p.get('relevance_score', 0), reverse=True)[:remaining_slots]
    logging.info(f"Secured {len(curated_neighborhood_pois)} Neighborhood POIs.")
    
    
    # --- Phase 3: Enrich and Format ---
    travel_time_map = {}
    doorstep_ids_to_enrich = [p['place_id'] for p in curated_doorstep_pois]
    if doorstep_ids_to_enrich:
        travel_time_map.update(get_batch_travel_times((lat, lng), doorstep_ids_to_enrich, api_key, quota_manager, api_cache, mode="walking"))

    neighborhood_ids_to_enrich = [p['place_id'] for p in curated_neighborhood_pois]
    if neighborhood_ids_to_enrich:
        travel_time_map.update(get_batch_travel_times((lat, lng), neighborhood_ids_to_enrich, api_key, quota_manager, api_cache, mode="driving"))

    def format_place(place):
        query_name_encoded = urllib.parse.quote_plus(place.get('name', ''))
        return {
            "place_id": place['place_id'], "name": place.get('name'), "types": place.get('types', []),
            "review_count": place.get('user_ratings_total', 0), "rating": place.get('rating', 0),
            "travel_time": travel_time_map.get(place['place_id'], 'N/A'),
            "Maps_link": f"https://www.google.com/maps/search/?api=1&query={query_name_encoded}&query_place_id={place['place_id']}"
        }

    structured_results = {
        "doorstep_places": [format_place(p) for p in curated_doorstep_pois],
        "neighborhood_places": [format_place(p) for p in curated_neighborhood_pois],
    }

    logging.warning(f"Successfully generated POI list with Hyper-Local First Discovery: {len(structured_results['doorstep_places'])} doorstep, {len(structured_results['neighborhood_places'])} neighborhood.")
    return structured_results


def format_structured_pois_for_llm(structured_pois: dict) -> str:
    content = []
    doorstep_places = structured_pois.get('doorstep_places', [])
    if doorstep_places:
        content.append("### Doorstep Experience (Immediate Walkable Area)")
        parts = []
        for p in doorstep_places:
            parts.append(f"- Place Name: {p.get('name', 'N/A')}\n  Link for href: {p.get('Maps_link', '#')}\n  Travel Time: {p.get('travel_time', 'N/A')}\n  Place Types: {', '.join(p.get('types', []))}")
        content.append("\n---\n".join(parts))

    neighborhood_places = structured_pois.get('neighborhood_places', [])
    if neighborhood_places:
        content.append("\n### Neighborhood Highlights (Short Walk or Drive)")
        parts = []
        for p in neighborhood_places:
             parts.append(f"- Place Name: {p.get('name', 'N/A')}\n  Link for href: {p.get('Maps_link', '#')}\n  Travel Time: {p.get('travel_time', 'N/A')}\n  Place Types: {', '.join(p.get('types', []))}")
        content.append("\n---\n".join(parts))

    if not content: return "No significant nearby places were found to describe the location."
    return "\n\n".join(content)


def discover_and_write_neighborhood_section(
    strategic_positioning_statement: str,
    development_name: str,
    property_coords: tuple[float, float],
    dynamic_writing_style: str,
    headline: str,
    api_cache: dict
) -> str:
    logging.info("--- Rendering Neighborhood Section with v2.2 Cost Optimization ---")

    quota_manager = GeminiVisionQuotaManager(daily_limit=1000)

    try:
        structured_pois = run_geospatial_agent_v2(property_coords, GOOGLE_GEOCODING_API_KEY, quota_manager, api_cache)

        if not structured_pois.get('doorstep_places') and not structured_pois.get('neighborhood_places'):
            logging.warning("No relevant POIs found. Returning default 'secluded location' text.")
            return f"<p>This property offers unparalleled privacy and a unique connection to its natural surroundings, ideal for those seeking an escape. Its exclusive setting is a key feature, providing a tranquil retreat from the bustle of daily life. Please inquire for specific details about local points of interest.</p>"

        formatted_poi_data = format_structured_pois_for_llm(structured_pois)

        llm_prompt_vars = {
            'dynamic_writing_style': dynamic_writing_style,
            'strategic_positioning_statement': strategic_positioning_statement,
            'formatted_poi_data': formatted_poi_data,
            'headline': headline,
            'development_name': development_name
        }

        prompt_to_call = prompt_create_location_narrative_html.format(**llm_prompt_vars)
        logging.info("Calling LLM to write creative location narrative from structured, factual data...")

        # Get the raw response from the LLM
        raw_html_output = call_llm_with_retry(prompt_to_call, max_tokens=2048, model=TOGETHER_LLM_MODEL)

        # --- [NEW] POST-PROCESSING STEP TO FIX FORMATTING ---
        # This regex finds all instances of **text** and replaces them with <strong>text</strong>
        cleaned_html_output = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', raw_html_output)

        return cleaned_html_output

    except Exception as e:
        logging.error(f"FATAL error in discover_and_write_neighborhood_section: {e}", exc_info=True)
        return f"<h2>{headline}</h2><p>We are currently gathering detailed information about this vibrant neighborhood. Please check back shortly for a curated guide to the best local experiences.</p>"
