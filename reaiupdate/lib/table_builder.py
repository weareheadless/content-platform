"""
table_builder.py — Standalone inventory table & JSON-LD builders.

Extracted from seo/seo_listings_sync.py to be reusable by the admin app.
All functions are pure: no class dependencies, no side effects.
"""

import json
import logging
import re
from typing import Any, Union


def _normalize_property_type(raw: Any) -> str:
    """Convert property_type (list or str) to a clean display string."""
    if isinstance(raw, list):
        # Take the first type, or join if multiple meaningful values
        cleaned = [str(t).strip() for t in raw if str(t).strip()]
        return cleaned[0].title() if cleaned else ''
    if isinstance(raw, str):
        return raw.strip().title()
    return ''

logger = logging.getLogger(__name__)

# ── Helpers replicated from seo_listings_sync (standalone) ──────────────

def _unit_has_price(unit: dict) -> bool:
    """Checks if a unit dictionary contains any valid, positive price."""
    if not isinstance(unit, dict):
        return False
    pricing_info = unit.get('pricing', {})
    if isinstance(pricing_info, dict):
        for key, value in pricing_info.items():
            if key != 'currency':
                try:
                    if float(value) > 0:
                        return True
                except (ValueError, TypeError):
                    continue
    pricing_options = unit.get('pricing_options', [])
    if isinstance(pricing_options, list):
        for option in pricing_options:
            if isinstance(option, dict) and 'price' in option:
                try:
                    if float(option['price']) > 0:
                        return True
                except (ValueError, TypeError):
                    continue
    return False


def _get_unit_size_m2(unit: dict) -> float | None:
    """Safely retrieves the unit size in square meters."""
    if not isinstance(unit, dict):
        return None
    try:
        size_m2 = unit.get('total_m2')
        if size_m2 is not None:
            val = float(size_m2)
            if val > 0:
                return val
        size_sqft = unit.get('total_sqft')
        if size_sqft is not None:
            val = float(size_sqft)
            if val > 0:
                return val * 0.092903
    except (ValueError, TypeError):
        return None
    return None


# ── Grouping ───────────────────────────────────────────────────────────

def group_inventory(unit_prices: list) -> list[dict]:
    """
    Group units by typology (same logic as inside seo_listings_sync).

    Uses rule-based grouping (analyze_data_consistency + get_canonical_typology)
    so it works without an LLM call.

    Returns processed_inventory sorted by name. Each entry:
    {name, anchor_slug, schema_type, property_type, bedrooms,
     available_count, total_count, sold_count, size_m2_range, price_range,
     sale_velocity, starting_price_usd, max_price_usd,
     representative_unit, all_units_in_group, available_units_in_group}
    """
    if not unit_prices:
        return []

    # --- Consistency analysis ---
    consistency_profile = _analyze_data_consistency(unit_prices)

    # --- Group by canonical typology ---
    typologies: dict[str, list[dict]] = {}
    for unit in unit_prices:
        group_name = _get_canonical_typology(unit, consistency_profile)
        if group_name not in typologies:
            typologies[group_name] = []
        typologies[group_name].append(unit)

    # --- Build processed inventory ---
    processed_inventory = []
    for name, units in typologies.items():
        if not units:
            continue

        available_units = [
            u for u in units
            if u.get('availability', '').lower() in ('available', 'disponible')
        ]
        total_count = len(units)
        available_count = len(available_units)
        sold_count = total_count - available_count

        # Price extraction (USD)
        prices_usd = _extract_prices_usd(available_units)
        starting_price_usd = min(prices_usd) if prices_usd else 0
        max_price_usd = max(prices_usd) if prices_usd else 0

        # Size extraction
        sizes_m2 = []
        all_bedrooms = []
        for u in units:
            s = _get_unit_size_m2(u)
            if s is not None:
                sizes_m2.append(s)
            try:
                all_bedrooms.append(int(u.get('bedrooms', 0)))
            except (ValueError, TypeError):
                pass

        size_m2_range = {
            'min': round(min(sizes_m2), 2) if sizes_m2 else 0,
            'max': round(max(sizes_m2), 2) if sizes_m2 else 0,
        }
        price_range = {
            'min': starting_price_usd,
            'max': max_price_usd,
        }

        # Sale velocity
        sold_percentage = round((sold_count / total_count) * 100) if total_count > 0 else 0
        sale_velocity = {
            'sold_count': sold_count,
            'available_count': available_count,
            'sold_percentage': sold_percentage,
            'available_percentage': 100 - sold_percentage,
        }

        anchor_slug = name.lower().replace(' ', '-').replace('/', '-').replace('+', '-and-')
        anchor_slug = re.sub(r'[^a-z0-9-]+', '', anchor_slug)

        representative_unit = units[0]
        prop_type = _normalize_property_type(representative_unit.get('property_type'))
        schema_type = _get_schema_type(prop_type)

        bedrooms = None
        try:
            b = representative_unit.get('bedrooms')
            if b is not None:
                bedrooms = int(float(b))
        except (ValueError, TypeError):
            pass

        processed_inventory.append({
            'name': name,
            'anchor_slug': anchor_slug,
            'schema_type': schema_type,
            'property_type': prop_type,
            'bedrooms': bedrooms,
            'available_count': available_count,
            'total_count': total_count,
            'sold_count': sold_count,
            'size_m2_range': size_m2_range,
            'price_range': price_range,
            'sale_velocity': sale_velocity,
            'starting_price_usd': starting_price_usd,
            'max_price_usd': max_price_usd,
            'representative_unit': representative_unit,
            'all_units_in_group': units,
            'available_units_in_group': available_units,
        })

    return sorted(processed_inventory, key=lambda x: x['name'])


def _analyze_data_consistency(units: list[dict], threshold: float = 0.9) -> dict:
    """Analyze which fields are consistently populated."""
    if not units:
        return {'is_model_valid': False, 'is_bedrooms_valid': False}
    total = len(units)
    model_count = 0
    bedrooms_count = 0
    for unit in units:
        model = str(unit.get('model', '') or '').strip()
        if model.lower() not in ('n/a', 'unit', 'residence', ''):
            model_count += 1
        beds_val = unit.get('bedrooms')
        if beds_val is not None and str(beds_val).strip() != '':
            try:
                if float(beds_val) >= 0:
                    bedrooms_count += 1
            except (ValueError, TypeError):
                pass
    return {
        'is_model_valid': (model_count / total) >= threshold,
        'is_bedrooms_valid': (bedrooms_count / total) >= threshold,
    }


def _get_canonical_typology(unit: dict, consistency_profile: dict) -> str:
    """Create a single definitive typology name for a unit (bedroom-first rule)."""
    model = str(unit.get('model', '') or '').strip()
    unit_prop_type = _normalize_property_type(unit.get('property_type'))
    beds = None
    try:
        b = unit.get('bedrooms')
        if b is not None and str(b).strip() != '':
            beds = int(float(b))
    except (ValueError, TypeError):
        pass

    if beds is not None and unit_prop_type:
        if beds == 0:
            return 'Studio'
        return f'{beds}-Bedroom {unit_prop_type.title()}'

    is_model_high_quality = False
    if consistency_profile.get('is_model_valid', False):
        if model:
            ml = model.lower()
            if ml not in ('n/a', 'unit', 'residence', '') and not model.isdigit():
                is_model_high_quality = True

    if is_model_high_quality:
        return model.title()

    if unit_prop_type:
        return unit_prop_type.title()

    size_m2 = _get_unit_size_m2(unit)
    if size_m2 and size_m2 > 0:
        return f'Typology-{round(size_m2)}-m2'

    return 'Studio / Efficiency Unit'


USER_FACING_TYPE_TO_SCHEMA_MAP = {
    'condo': 'Apartment', 'condominium': 'Apartment', 'depto': 'Apartment',
    'departamento': 'Apartment', 'apartment': 'Apartment', 'appt': 'Apartment',
    'penthouse': 'Apartment', 'ph': 'Apartment', 'studio': 'Apartment',
    'estudio': 'Apartment', 'loft': 'Apartment',
    'house': 'House', 'casa': 'House', 'villa': 'House', 'townhouse': 'House',
    'land': 'Landform', 'terreno': 'Landform', 'lote': 'Landform',
    'local': 'Store', 'commercial': 'Store', 'oficina': 'Store', 'store': 'Store',
    'residence': 'Residence', 'residencia': 'Residence', 'development': 'Residence',
    'default': 'Residence',
}


def _get_schema_type(user_type: str) -> str:
    """Map user-facing property type to schema.org type."""
    if not user_type:
        return 'Residence'
    return USER_FACING_TYPE_TO_SCHEMA_MAP.get(user_type.lower().strip(), 'Residence')


def _extract_prices_usd(units: list[dict], exchange_rate: float = 0) -> list[float]:
    """Extract USD prices from a list of units."""
    prices = []
    for unit in units:
        if not _unit_has_price(unit):
            continue
        pricing_options = unit.get('pricing_options', [])
        if isinstance(pricing_options, list):
            currency = (unit.get('currency') or 'MXN').upper()
            for option in pricing_options:
                try:
                    price_val = float(option['price'])
                    if price_val > 0:
                        if currency == 'MXN' and exchange_rate > 0:
                            prices.append(price_val / exchange_rate)
                        else:
                            prices.append(price_val)
                except (ValueError, TypeError):
                    continue
    return prices


# ── HTML table builder ─────────────────────────────────────────────────

def build_inventory_table(processed_inventory: list[dict], exchange_rate: float) -> str:
    """
    Generates a robust, dynamic, and visually appealing HTML table for unit inventory.

    VERSION 3.0 - DYNAMIC & URGENCY-DRIVEN AESTHETICS

    This version introduces several key visual upgrades to make the table more
    intuitive and effective for users, particularly investors:

    - Color-Coded Pricing: Prices for available typologies are shown in green,
      while sold-out typologies display a bold "SOLD OUT" message in red to
      create a sense of urgency and social proof.
    - Sales Velocity Bar: The availability column is replaced with a dynamic
      progress bar, visually representing the percentage of units sold for each
      typology, offering an at-a-glance understanding of demand.
    - Row Highlighting: Summary rows are subtly color-coded (light green for
      available, light red for sold out) to enhance readability and status recognition.
    - Guaranteed Visibility: The table logic ensures that sold-out categories
      remain visible, reinforcing the project's desirability.
    - Modal Support: Continues to support the frontend JavaScript-powered modal
      for floor plans and images with specific classes and data attributes.
    """
    if not processed_inventory:
        return "<p>Inventory details are currently being updated.</p>"

    # --- STYLING (Upgraded for dynamic colors and progress bar) ---
    wrapper_style = "overflow-x:auto; -webkit-overflow-scrolling:touch; border-radius:8px; border:1px solid #e2e8f0;"
    table_style = "width:100%; min-width:800px; border-collapse:collapse; background-color:#ffffff; color:#1a202c; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; font-size:16px; table-layout: fixed;"
    th_style = "background-color:#f8f9fa; font-weight:600; padding:15px; text-align:left; border-bottom:2px solid #dee2e6;"
    summary_flex_row_style = "display:flex; width:100%; align-items:center; cursor:pointer;"
    summary_cell_style = "padding:15px; text-align:left; border-bottom:1px solid #e2e8f0; box-sizing:border-box;"
    strong_style = "font-weight:600; color:#000;"
    details_content_style = "padding:20px; background-color:#f7fafc; border-bottom:1px solid #e2e8f0;"
    sub_table_style = "width:100%; border-collapse:collapse;"
    sub_th_style = "background-color:#edf2f7; font-weight:600; padding:12px; text-align:left; border-bottom:1px solid #e2e8f0;"
    sub_td_style = "padding:12px; text-align:left; border-bottom:1px solid #e2e8f0; vertical-align:top;"
    asset_link_style = "color:#2b6cb0; text-decoration:none; margin-right:8px;"

    # --- New Styles for Urgency and Clarity ---
    sold_out_text_style = "color:#dc3545; font-weight:bold;"
    available_text_style = "color:#28a745; font-weight:bold;"
    sold_out_row_bg_style = "background-color: #fcebe9;"
    available_row_bg_style = "background-color: #e6f4ea;"

    # --- New Styles for Progress Bar ---
    progress_bar_container_style = "width: 90%; background-color: #e9ecef; border-radius: 4px; overflow: hidden; display: flex; height: 12px;"
    progress_bar_fill_sold_style = "background-color: #dc3545;" # Red for sold
    progress_bar_fill_available_style = "background-color: #ffc107;" # Amber for remaining

    html = [f'<div style="{wrapper_style}">', f'<table style="{table_style}">', '<thead><tr>']
    main_headers = { 'Model / Typology': '25%', 'Size (m²)': '15%', 'Bedrooms': '10%', 'Sales Velocity': '20%', 'Starting Price (USD)': '20%', 'Assets': '10%' }
    for header, width in main_headers.items():
        html.append(f'<th style="{th_style} width:{width};">{header}</th>')
    html.extend(['</tr></thead>', '<tbody>'])

    for typology_group in processed_inventory:
        name = typology_group['name']
        units_in_model = typology_group['all_units_in_group']
        available_units_for_summary = typology_group['available_units_in_group']
        available_count_in_model = typology_group['available_count']
        total_in_model = len(units_in_model)
        anchor_slug = typology_group['anchor_slug']

        display_name = name.title()
        sizes_m2, bedrooms_list = [], []
        
        # --- Collect data regardless of availability for display ---
        for unit in units_in_model:
            size_in_m2 = _get_unit_size_m2(unit)
            if size_in_m2 is not None: sizes_m2.append(size_in_m2)
            try: bedrooms_list.append(int(unit.get('bedrooms')))
            except (ValueError, TypeError, AttributeError): pass

        # --- Conditional Logic for Price, Style, and Background ---
        price_str = ""
        price_display_style = ""
        summary_row_bg_style = ""

        if available_count_in_model > 0:
            prices_usd = []
            for unit in available_units_for_summary:
                if _unit_has_price(unit):
                    pricing_options = unit.get('pricing_options', [])
                    if isinstance(pricing_options, list):
                        currency = (unit.get('currency') or 'MXN').upper()
                        for option in pricing_options:
                            try:
                                price_val = float(option['price'])
                                if price_val > 0: prices_usd.append(price_val / exchange_rate if currency == 'MXN' and exchange_rate > 0 else price_val)
                            except (ValueError, TypeError): continue
            
            price_str = f"~${round(min(prices_usd)):,}" if prices_usd else "Inquire"
            price_display_style = available_text_style
            summary_row_bg_style = available_row_bg_style
        else:
            price_str = "SOLD OUT"
            price_display_style = sold_out_text_style
            summary_row_bg_style = sold_out_row_bg_style
        
        size_str = f"{min(sizes_m2):.2f} - {max(sizes_m2):.2f}" if len(set(sizes_m2)) > 1 else (f"{sizes_m2[0]:.2f}" if sizes_m2 else "N/A")
        beds_str = f"{min(bedrooms_list)} - {max(bedrooms_list)}" if len(set(bedrooms_list)) > 1 else (f"{bedrooms_list[0]}" if bedrooms_list else "N/A")

        # --- Sales Velocity Progress Bar ---
        sold_count = total_in_model - available_count_in_model
        sold_percentage = (sold_count / total_in_model) * 100 if total_in_model > 0 else 100
        available_percentage = 100 - sold_percentage
        
        velocity_bar_html = (
            f'<div style="display:flex; align-items:center; gap:8px;">'
            f'<span>{available_count_in_model} left</span>'
            f'<div title="{sold_percentage:.0f}% Sold ({sold_count} of {total_in_model})" style="{progress_bar_container_style}">'
            f'<div style="{progress_bar_fill_sold_style} width:{sold_percentage}%;"></div>'
            f'<div style="{progress_bar_fill_available_style} width:{available_percentage}%;"></div>'
            f'</div>'
            f'</div>'
        )

        html.append(f'<tr id="{anchor_slug}"><td colspan="{len(main_headers)}" style="padding:0; margin:0;"><details>')
        html.append(f'<summary style="list-style:none; display:block;"><div style="{summary_flex_row_style} {summary_row_bg_style}">')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Model / Typology"]};"><strong style="{strong_style}">{display_name}</strong> <span style="font-size:12px;">▼</span></div>')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Size (m²)"]};">{size_str}</div>')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Bedrooms"]};">{beds_str}</div>')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Sales Velocity"]};">{velocity_bar_html}</div>')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Starting Price (USD)"]};"><span style="{price_display_style}">{price_str}</span></div>')
        html.append(f'<div style="{summary_cell_style} width:{main_headers["Assets"]};"></div>') # Kept for alignment
        html.append('</div></summary>')

        # --- Detailed unit list (no changes to this logic) ---
        html.append(f'<div style="{details_content_style}"><table style="{sub_table_style}"><thead><tr>')
        sub_headers = ['Unit', 'Status', 'Price (USD)', 'Size (m²)', 'Floor Plan', 'Images']
        for header in sub_headers: html.append(f'<th style="{sub_th_style}">{header}</th>')
        html.append('</tr></thead><tbody>')

        for unit in sorted(units_in_model, key=lambda u: u.get('unit', '')):
            unit_price_usd_display = "N/A"
            if _unit_has_price(unit):
                pricing_options = unit.get('pricing_options', [])
                if pricing_options and isinstance(pricing_options[0], dict):
                    try:
                        price_val = float(pricing_options[0].get('price', 0))
                        if price_val > 0:
                           usd_val = price_val / exchange_rate if (unit.get('currency') or 'MXN').upper() == 'MXN' and exchange_rate > 0 else price_val
                           unit_price_usd_display = f"${round(usd_val):,}"
                    except (ValueError, TypeError): pass

            status = unit.get("availability", "Unknown").title()
            status_html = f'<strong style="color:#28a745;">{status}</strong>' if status.lower() in ['available', 'disponible'] else f'<span style="color:#6c757d;">{status}</span>'

            unit_size_display = "N/A"
            size_in_m2 = _get_unit_size_m2(unit)
            if size_in_m2 is not None: unit_size_display = f"{size_in_m2:.2f}"

            html.append('<tr>')
            html.append(f'<td style="{sub_td_style}"><strong style="{strong_style}">{unit.get("unit", "N/A")}</strong></td>')
            html.append(f'<td style="{sub_td_style}">{status_html}</td>')
            html.append(f'<td style="{sub_td_style}">{unit_price_usd_display}</td>')
            html.append(f'<td style="{sub_td_style}">{unit_size_display}</td>')

            floor_plan_link_html = ""
            if floor_plan_url := unit.get("floor_plan_url"):
                floor_plan_link_html = (
                    f'<a href="{floor_plan_url}" '
                    f'class="reai-modal-trigger" '
                    f'data-modal-src="{floor_plan_url}" '
                    f'style="{asset_link_style}" '
                    f'onclick="return false;">View</a>'
                )
            html.append(f'<td style="{sub_td_style}">{floor_plan_link_html}</td>')

            image_links = []
            for i, img_url in enumerate(unit.get('image_urls', [])[:5]):
                 image_links.append(
                    f'<a href="{img_url}" '
                    f'class="reai-modal-trigger" '
                    f'data-modal-src="{img_url}" '
                    f'style="{asset_link_style}" '
                    f'onclick="return false;">Image {i+1}</a>'
                )
            html.append(f'<td style="{sub_td_style}">{" ".join(image_links)}</td>')
            html.append('</tr>')

        html.extend(['</tbody></table></div></details></td></tr>'])
    html.extend(['</tbody>', '</table>', '</div>'])
    return "".join(html)



def create_financing_plans_html_table(financing_plans: list) -> str:
    """
    Generates a responsive HTML table to display developer financing plans.
    If the input list is empty or invalid, it returns an empty string.
    """
    if not financing_plans or not isinstance(financing_plans, list):
        return ""

    # --- STYLING (MODIFIED FOR WHITE BACKGROUND) ---
    wrapper_style = "overflow-x:auto; -webkit-overflow-scrolling:touch; border-radius:8px; border:1px solid #dee2e6;"
    table_style = "width:100%; min-width:600px; border-collapse:collapse; background-color:#ffffff; color:#212529; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; font-size:16px;"
    th_style = "background-color:#f8f9fa; font-weight:600; padding:15px; text-align:left; border-bottom:2px solid #dee2e6;"
    td_style = "padding:15px; text-align:left; border-bottom:1px solid #dee2e6;"



# ── JSON-LD builder ────────────────────────────────────────────────────

def build_json_ld(processed_inventory: list[dict], payload: dict, dev_name: str) -> dict:
    """
    Generate schema.org JSON-LD dict. Must match _assemble_json_ld_data() at lines 2945-3085.
    Returns a dict, NOT a JSON string.

    The hybrid model uses ["ApartmentComplex", "Product"] multi-type to support
    both descriptive (ApartmentComplex) and transactional (Product) properties.
    """
    # --- Derive inventory summary & aggregates from processed_inventory ---
    total_units = sum(g.get('total_count', 0) for g in processed_inventory)
    available_count = sum(g.get('available_count', 0) for g in processed_inventory)

    all_prices_usd = []
    all_bedrooms = []
    all_sizes_m2 = []
    for g in processed_inventory:
        if g['starting_price_usd'] > 0:
            all_prices_usd.append(g['starting_price_usd'])
        if g['max_price_usd'] > 0:
            all_prices_usd.append(g['max_price_usd'])
        if g['bedrooms'] is not None:
            all_bedrooms.append(g['bedrooms'])
        if g['size_m2_range']['min'] > 0:
            all_sizes_m2.append(g['size_m2_range']['min'])
        if g['size_m2_range']['max'] > 0:
            all_sizes_m2.append(g['size_m2_range']['max'])

    aggregates = {
        'bedrooms_min': min(all_bedrooms) if all_bedrooms else 0,
        'bedrooms_max': max(all_bedrooms) if all_bedrooms else 0,
        'size_m2_min': min(all_sizes_m2) if all_sizes_m2 else 0.0,
        'size_m2_max': max(all_sizes_m2) if all_sizes_m2 else 0.0,
        'q_price_usd_min': round(min(all_prices_usd)) if all_prices_usd else 0,
        'q_price_usd_max': round(max(all_prices_usd)) if all_prices_usd else 0,
    }
    inventory_summary = {
        'total_units': total_units,
        'available_count': available_count,
    }

    # --- SINGLE-UNIT (e.g., a House) LOGIC ---
    if not (len(processed_inventory) > 1 or total_units > 1):
        schema_type = _get_schema_type(payload.get('property_type_for_filter', 'Condo'))
        single_unit_json_ld = {
            '@context': 'https://schema.org',
            '@type': [schema_type, 'Product'],
            'name': dev_name,
            'description': payload.get('meta_description'),
        }

        if (bedrooms := aggregates.get('bedrooms_min', 0)) > 0:
            single_unit_json_ld['numberOfBedrooms'] = bedrooms
        if (size_m2 := aggregates.get('size_m2_min', 0)) and size_m2 > 0:
            single_unit_json_ld['floorSize'] = {
                '@type': 'QuantitativeValue',
                'value': str(round(size_m2)),
                'unitText': 'MTK',
            }

        if images := payload.get('images', []):
            if isinstance(images, list) and images:
                single_unit_json_ld['image'] = [
                    img.get('srcset', {}).get('default', img.get('url'))
                    for img in images[:5] if isinstance(img, dict)
                ]

        if geo_intel := payload.get('geo_intelligence'):
            if postal_address := geo_intel.get('schema_org_postal_address'):
                single_unit_json_ld['address'] = postal_address

        if (price := aggregates.get('q_price_usd_min', 0)) > 0:
            offer_details = {
                '@type': 'Offer',
                'priceCurrency': 'USD',
                'price': str(round(price)),
            }
            if developer_details := payload.get('developer_details'):
                if developer_name := developer_details.get('name'):
                    offer_details['seller'] = {'@type': 'Organization', 'name': developer_name}
            single_unit_json_ld['offers'] = offer_details

        return single_unit_json_ld

    # --- MULTI-UNIT (ApartmentComplex) LOGIC ---
    json_ld = {
        '@context': 'https://schema.org',
        '@type': ['ApartmentComplex', 'Product'],
        'name': dev_name,
        'description': payload.get('meta_description'),
        'mainEntityOfPage': {
            '@type': 'WebPage',
            '@id': payload.get('property_url'),
        },
    }

    # ApartmentComplex-specific
    if amenities := payload.get('amenities_list', []):
        json_ld['amenityFeature'] = [
            {'@type': 'LocationFeatureSpecification', 'name': amenity}
            for amenity in amenities
        ]
    if available_count > 0:
        json_ld['numberOfAvailableAccommodationUnits'] = {
            '@type': 'QuantitativeValue',
            'value': str(available_count),
        }

    # Product-specific
    if images := payload.get('images', []):
        if isinstance(images, list) and images:
            json_ld['image'] = [
                img.get('srcset', {}).get('default', img.get('url'))
                for img in images[:5] if isinstance(img, dict)
            ]

    if developer_details := payload.get('developer_details'):
        if developer_name := developer_details.get('name'):
            json_ld['brand'] = {'@type': 'Organization', 'name': developer_name}

    aggregate_offer = {
        '@type': 'AggregateOffer',
        'priceCurrency': 'USD',
        'offerCount': available_count,
        'lowPrice': str(round(aggregates.get('q_price_usd_min', 0))),
        'highPrice': str(round(aggregates.get('q_price_usd_max', 0))),
        'offers': [],
    }

    parent_images = json_ld.get('image')
    parent_address = None
    if geo_intel := payload.get('geo_intelligence'):
        if postal_address := geo_intel.get('schema_org_postal_address'):
            parent_address = postal_address

    for typology in processed_inventory:
        min_price = typology.get('starting_price_usd', 0)
        max_price = typology.get('max_price_usd', 0)
        if min_price <= 0:
            continue

        offer = {
            '@type': 'Offer',
            'name': typology['name'],
            'url': f"{payload.get('property_url', '')}#{typology['anchor_slug']}",
        }

        if max_price > min_price:
            offer['priceSpecification'] = {
                '@type': 'PriceSpecification',
                'priceCurrency': 'USD',
                'minPrice': str(round(min_price)),
                'maxPrice': str(round(max_price)),
            }
        else:
            offer['price'] = str(round(min_price))
            offer['priceCurrency'] = 'USD'

        schema_type = typology.get('schema_type', 'Place')
        rep_unit = typology['representative_unit']
        item_offered = {'@type': schema_type, 'name': typology['name']}

        if parent_address:
            item_offered['address'] = parent_address

        # Only add floorSize/numberOfBedrooms for Accommodation types
        if schema_type in ('Apartment', 'House', 'Residence'):
            if (bedrooms := rep_unit.get('bedrooms')) is not None:
                try:
                    item_offered['numberOfBedrooms'] = int(float(bedrooms))
                except (ValueError, TypeError):
                    pass

            if (size_m2 := _get_unit_size_m2(rep_unit)) and size_m2 > 0:
                item_offered['floorSize'] = {
                    '@type': 'QuantitativeValue',
                    'value': str(round(size_m2)),
                    'unitText': 'MTK',
                }

        if layout_url := rep_unit.get('floor_plan_url'):
            item_offered['image'] = layout_url
        elif parent_images and isinstance(parent_images, list) and parent_images:
            item_offered['image'] = parent_images[0]

        offer['itemOffered'] = item_offered
        aggregate_offer['offers'].append(offer)

    json_ld['offers'] = aggregate_offer
    return json_ld
