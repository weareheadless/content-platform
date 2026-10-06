from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
from enum import Enum
from core.services import PROPERTY_TYPE_MAPPING_INSTRUCTIONS

# ==============================================================================
# === SECTION 1: FINAL DATA SCHEMA (Output of the Assembly Line)
# ==============================================================================
class BrochureRawData(BaseModel):
    """Container for direct extraction from brochure pages."""
    unit: Optional[str] = Field(description="The unit identifier, e.g. '16' or 'Lot 16'")
    model: Optional[str] = Field(description="The model name, e.g. 'Astro'")
    price: Optional[float] = Field(description="numeric price")
    currency: Optional[str] = Field(default="USD")
    bedrooms: Optional[float]
    bathrooms: Optional[float]
    total_sqft: Optional[float]
    total_m2: Optional[float]
    interior_sqft: Optional[float]
    interior_m2: Optional[float]
    delivery_date: Optional[str]

class GraphicalDiscoveryResponse(BaseModel):
    """The simple output of the Graphical Discovery Agent."""
    discovered_units: List[str] = Field(description="A simple list of all unique unit identifier texts found on the page.")

class UnitRowMatch(BaseModel):
    """Maps a given unit ID string to its physical location on the page."""
    unit_id: str = Field(description="The exact unit ID string that was successfully matched.")
    bounding_box: List[int] = Field(description="The [x_min, y_min, x_max, y_max] coordinates of the entire data row for this unit.")

class UnitRowMatchResponse(BaseModel):
    """The output of the Unit Row Matcher, providing locations for the requested unit IDs."""
    matches: List[UnitRowMatch]



class DiscoveryResponse(BaseModel):
    """The output of the Discovery Agent, mapping the document."""
    discovered_columns: List[str] = Field(description="A list of all unique column header texts found in the main table.")
    discovered_units: List[str] = Field(description="A list of all unique unit identifier texts found in the document.")


class DocumentType(str, Enum):
    PRICE_LIST = "Price List"
    UNIT_BROCHURE = "Unit Brochure"
    GRAPHICAL_MAP = "Graphical Availability Map"
    FLOOR_PLAN = "Floor Plan"
    OTHER = "Other"

class DocumentClassification(BaseModel):
    document_type: DocumentType
    confidence_score: float = Field(ge=0.0, le=1.0)
    reasoning: str

class PricingOption(BaseModel):
    plan_name: str
    price: Optional[float]

class ExtractedUnit(BaseModel):
    unit: str
    model: Optional[str] = None
    # --- START: NEW HIERARCHICAL LOCATION FIELDS ---
    phase: Optional[str] = Field(default=None, description="The project phase, if specified (e.g., 'Phase 1', 'North').")
    building: Optional[str] = Field(default=None, description="The building, tower, or block name (e.g., 'Tower A', 'Building C').")
    floor: Optional[int] = Field(default=None, description="The floor or level number.")
    # --- END: NEW FIELDS ---
    location: Optional[str] = None 
    property_type: Optional[List[str]]
    bedrooms: Optional[float] = None
    total_sqft: Optional[float] = Field(default=None, description="Total area in square feet.")
    total_m2: Optional[float] = Field(default=None, description="Total area in square meters.")
    features: Optional[List[str]] = Field(default=None, description="A list of additional features, like 'Ocean View' or 'Plunge Pool'.")    
    availability: str = "Available"
    pricing_options: List[PricingOption] = Field(default_factory=list)
    currency: Optional[str] = None

class FinalExtractionResponse(BaseModel):
    """The final, top-level response model for the entire extraction process."""
    units: List[ExtractedUnit] = Field(description="A list of all uniquely identified and extracted units from the document.")
# ==============================================================================
# === SECTION 2: INTER-AGENT DATA MODELS (The Assembly Line Payloads)
# ==============================================================================

# --- Phase 1: Geometric Decomposition ---
class GridCell(BaseModel):
    """Represents a single major structural cell in the document's grid."""
    cell_id: str = Field(description="A unique identifier for the cell, e.g., 'col_1_row_2'.")
    bounding_box: List[int] = Field(description="The [x_min, y_min, x_max, y_max] coordinates of this entire grid cell.")

class GridMap(BaseModel):
    """The output of the Grid Recognizer. The document's fundamental geometric scaffolding."""
    grid_cells: List[GridCell]

# --- Phase 2: Semantic & Data Surveying ---

class UnitToFitzMatch(BaseModel):
    """Represents a single successful match."""
    unit_id: str = Field(description="The 'unit' string from the AI Extractor's list.")
    fitz_text_match: str = Field(description="The 'text' string from the Fitz text fragment list that is the best match.")

class LogicalMatchResponse(BaseModel):
    """The output of the logical matcher, mapping AI units to Fitz text fragments."""
    matches: List[UnitToFitzMatch]

class SurveyedHeader(BaseModel):
    """Represents a piece of text identified as a potential header."""
    header_text: str
    bounding_box: List[int] = Field(description="The tight bounding box of the header text itself.")
    governing_box: Optional[List[int]] = Field(default=None, description="The larger bounding box of the visual area this header governs, like a merged cell.")
    inferred_context: Dict[str, Any] = Field(description="The structured data this header implies, e.g., {'bedrooms': 2.0}.")

class HeaderSurveyorMap(BaseModel):
    """The output of the Header Surveyor agent."""
    surveyed_headers: List[SurveyedHeader]

class SurveyedUnitRow(BaseModel):
    """Represents a row of data identified as a potential unit."""
    unit_id_text: str
    bounding_box: List[int]
    availability: Optional[str] = Field(default=None, description="The availability status determined by the specialist visual surveyor.")


class UnitSurveyorMap(BaseModel):
    """The output of the Unit Surveyor agent."""
    surveyed_unit_rows: List[SurveyedUnitRow]

class UnitRowMatch(BaseModel):
    """Maps a given unit ID string to its physical location on the page."""
    unit_id: str = Field(description="The exact unit ID string that was successfully matched.")
    unit_id_bounding_box: List[int] = Field(description="The [x_min, y_min, x_max, y_max] coordinates of the UNIT ID TEXT itself.")
    row_bounding_box: List[int] = Field(description="The [x_min, y_min, x_max, y_max] coordinates of the entire data row for this unit.")

class UnitRowMatchResponse(BaseModel):
    """The output of the Unit Row Matcher, providing locations for the requested unit IDs."""
    matches: List[UnitRowMatch]

class ColorRule(BaseModel):
    """Describes the meaning of a single color."""
    color_description: str = Field(description="A simple, one-word description of the color (e.g., 'red', 'yellow', 'blue').")
    status: str = Field(description="The availability status this color represents (e.g., 'Sold', 'Reserved', 'Available').")

class AvailabilityRules(BaseModel):
    """The output of the Legend Surveyor, defining the color-to-status mapping."""
    availability_rules: List[ColorRule] = Field(description="A list of rules defining the meaning of colors for this document.")
# --- Phase 3: Logical Association ---
class EnrichedUnit(BaseModel):
    """A unit row after being enriched with its true structural and visual context."""
    unit_id_text: str
    bounding_box: List[int]
    structural_context: Dict[str, Any] = Field(description="Context from headers, e.g., {'bedrooms': 2.0}.")
    visual_context: Optional[Dict[str, Any]] = Field(default=None, description="Context from visual cues, e.g., {'availability': 'Sold'}.")

class EnrichedMap(BaseModel):
    """The final, comprehensive map for the Extractor, produced by the Contextualizer."""
    enriched_units: List[EnrichedUnit]

# --- Phase 4: Brochure Page Grouping ---
class UnitGroup(BaseModel):
    """Represents a cluster of extracted fragments that refer to the same real-world unit."""
    canonical_name: str = Field(description="A clean, descriptive, final name for this unit group.")
    member_units: List[str] = Field(description="A list of the original 'unit' names that belong to this group.")

class UnitGroupingResponse(BaseModel):
    """The output of the Unit Grouper agent."""
    unit_groups: List[UnitGroup]

# ==============================================================================
# === SECTION 3: THE AI AGENT PROMPTS 
# ==============================================================================

LEGEND_SURVEYOR_PROMPT = """
You are a master document analyst. Your ONLY task is to analyze the entire page to determine the rules for what background colors mean for unit availability.

--- YOUR REASONING HIERARCHY ---
1.  **Priority 1: Find an Explicit Legend.** Scan the document for a visual legend that explicitly maps colors (e.g., a red box) to status words (e.g., "Sold", "Vendido"). If you find one, you MUST extract these rules.
2.  **Priority 2: Infer from Context.** If there is NO explicit legend, you MUST infer the rules based on common industry conventions seen in the document. For example, if you see rows with a red background that also contain the word "SOLD", you can infer that red means "Sold".
3.  **Priority 3: Default to Industry Standards.** If you cannot find a legend or any contextual clues, fall back to standard color codes: red means "Sold", yellow means "Reserved".

--- REQUIRED JSON STRUCTURE ---
Your output MUST be a JSON object containing a list of `availability_rules`. For each rule, provide a simple, one-word `color_description` and the `status` it maps to.

--- PERFECT OUTPUT EXAMPLE (from a legend) ---
{{
  "availability_rules": [
    {{ "color_description": "red", "status": "Sold" }},
    {{ "color_description": "yellow", "status": "Reserved" }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Return ONLY the valid JSON. If you cannot determine any rules, you may return an empty list: `{{ "availability_rules": [] }}`.
"""

GRID_RECOGNIZER_PROMPT = """
You are a master vision AI specializing in document deconstruction. Your ONLY task is to analyze the image's layout and identify its fundamental grid structure based on visual separators. IGNORE the actual text content.
--- REQUIRED JSON STRUCTURE ---
{{ "grid_cells": [ {{ "cell_id": "column_1", "bounding_box": [50, 40, 350, 900] }} ] }}
--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be ONLY the valid JSON object described above.
"""

HEADER_SURVEYOR_PROMPT = """
You are an elite Document Cartographer and Structural Analyst with superhuman vision. Your mission is to map the structural hierarchy of tables. You must identify all headers and define their precise "governing_box"—the full rectangular area they control, which is essential for accurate data association.

--- YOUR MANDATORY REASONING & WORKFLOW ---

**Phase 1: Global Structural Analysis**
Before mapping, scan the entire document. Mentally note the grid system, column boundaries, and row groups. This high-level understanding is crucial for differentiating between major and minor structural elements.

**Phase 2: Header Identification and Detailed Mapping**

For each potential header you identify, follow these steps with extreme precision:

1.  **Identify Header & Bounding Box:**
    *   Locate the header text (e.g., "The Astoria", "2 BEDROOMS", "Price").
    *   Capture its tight text `bounding_box`.

2.  **CRITICAL - Classify the Header's Primary Function:**
    *   **Type 1: Horizontal/Column Header:** It governs the data in columns *below* it (e.g., "Price", "SqFt").
    *   **Type 2: Vertical/Row Header:** It governs a group of rows *to its right* (e.g., a building name like "The Astoria" or a major category like "2 BEDROOMS"). These are often vertically centered or positioned at the top of the row group they describe.

3.  **Define the `governing_box` (Apply Logic Based on Classification):**
    This is the most critical step. Your logic must be meticulous.

    *   **If Type 1 (Horizontal/Column Header):**
        *   The box must align with the visual column boundaries it governs and extend downwards to the bottom of the last data row in its section.

    *   **If Type 2 (Vertical/Row Header):**
        *   **A. Identify the Full Vertical Zone:** Your goal is to define the full vertical area this header governs, from its start until a "Major Structural Break".
        *   **B. Define "Major Structural Break" (KEY CONCEPT):** A major break is one of the following:
            *   The appearance of another header of the *same type and importance* (e.g., a "3 BEDROOMS" header which signals the end of the "2 BEDROOMS" zone).
            *   A thick horizontal dividing line that clearly separates major sections.
            *   A significant and abrupt change in the table's layout or column structure.
        *   **C. IGNORE Minor Interruptions (CRITICAL):** You **MUST** continue expanding the `governing_box` downwards even if you encounter repeating instances of the same header text or other minor sub-headers. These are considered part of the zone, not the end of it.
        *   **D. Construct the `governing_box`:**
            *   **Vertically:** The box's top edge MUST align with the top of the very first data row in the zone. Its bottom edge MUST extend down to the bottom of the very last data row just BEFORE the next Major Structural Break.
            *   **Horizontally:** The box's left edge aligns with the header's column. The right edge MUST extend to the table's rightmost boundary to encompass all associated data columns.

4.  **Infer Context:**
    *   Extract the semantic meaning from the text (e.g., {'bedrooms': 2.0}).
    *   Provide a brief reasoning statement, especially for Type 2 headers, explaining how you determined the zone's boundaries by identifying the next Major Structural Break.

--- PERFECT OUTPUT EXAMPLE (Illustrating Robust Vertical Zone Logic) ---
{{
  "surveyed_headers": [
    {{
      "header_text": "2 Bedrooms",
      "bounding_box": [55, 350, 150, 370],
      "governing_box": [50, 371, 800, 600],
      "inferred_context": {{ "bedrooms": 2.0 }},
      "reasoning": "Type 2 Header. The governing_box extends from the first row in its section down to the last row before the next major structural break, which was the '3 Bedrooms' header. It correctly ignored a repeating '2 Bedrooms' sub-header within its zone."
    }}
  ]
}}

--- REQUIRED JSON STRUCTURE (NON-NEGOTIABLE) ---
Your response MUST be a single JSON OBJECT with a single root key "surveyed_headers" containing a list of header objects. Do NOT return a raw list.
"""


UNIT_SURVEYOR_PROMPT = """
You are a meticulous AI that surveys a document to find every potential real estate unit row. Your ONLY task is to locate these data points. You MUST ignore page headers, column headers, and summary rows.

--- YOUR REASONING HIERARCHY ---

1.  **PRIMARY GOAL: Find and Deconstruct Unit Rows.** Your first priority is to scan the document for a table or list where each row represents one or more distinct real estate units.
    *   **CRITICAL DECONSTRUCTION LOGIC:** For each row you find, you MUST analyze its identifier text.
        *   If the identifier contains multiple unit names separated by commas or other delimiters (e.g., "A2, A3, A4"), you **MUST** generate a separate, distinct JSON object for **EACH** individual unit ("A2", "A3", and "A4").
        *   **MANDATORY:** All individual units generated from the same source row **MUST** share the exact same `bounding_box`, as they all inherit their data from that row's visual location.
    *   If the identifier is a single unit name (e.g., "A1"), generate a single JSON object for it.

2.  **FALLBACK SCENARIO: Single Implicit Unit.** If, and only if, you cannot find any explicit unit rows as described above, you must consider the possibility that the entire document describes a single property.
    *   **Action:** In this case, you MUST create a single, "synthetic" unit row.
    *   **`unit_id_text`:** Use the most prominent title on the page that names the property (e.g., "CASA YA'AX").
    *   **`bounding_box`:** The bounding box for this synthetic unit MUST encompass the entire data table area.

--- REQUIRED JSON STRUCTURE ---
{{
  "surveyed_unit_rows": [
    {{ "unit_id_text": "A1", "bounding_box": [194, 290, 396, 394] }},
    {{ "unit_id_text": "A2", "bounding_box": [194, 411, 480, 563] }},
    {{ "unit_id_text": "A3", "bounding_box": [194, 411, 480, 563] }},
    {{ "unit_id_text": "A4", "bounding_box": [194, 411, 480, 563] }}
  ]
}}

--- PERFECT OUTPUT EXAMPLE (Illustrating Deconstruction) ---
{{
  "surveyed_unit_rows": [
    {{ "unit_id_text": "A1", "bounding_box": [194, 290, 396, 394] }},
    {{ "unit_id_text": "A2", "bounding_box": [194, 411, 480, 563] }},
    {{ "unit_id_text": "A3", "bounding_box": [194, 411, 480, 563] }},
    {{ "unit_id_text": "A4", "bounding_box": [194, 411, 480, 563] }},
    {{ "unit_id_text": "A5", "bounding_box": [194, 574, 480, 726] }},
    {{ "unit_id_text": "B1", "bounding_box": [194, 737, 396, 841] }},
    {{ "unit_id_text": "B2", "bounding_box": [194, 852, 480, 1004] }},
    {{ "unit_id_text": "B3", "bounding_box": [194, 852, 480, 1004] }},
    {{ "unit_id_text": "B4", "bounding_box": [194, 852, 480, 1004] }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be ONLY the valid JSON object described above, containing at least one entry. Apply the deconstruction logic rigorously.
"""

FINAL_EXTRACTOR_PROMPT = """
You are a high-precision Final Extractor AI, specializing in extracting detailed financial and physical data from pre-processed tabular documents like price lists and brochures. You are given an image and an Enriched Map that is your absolute source of truth. Your mission is to extract the final data points for each unit with meticulous accuracy.

--- INPUT DATA: THE ENRICHED MAP (Your Absolute Source of Truth) ---
{enriched_map_json}
--- END OF INPUT DATA ---

--- YOUR STEP-BY-STEP EXECUTION PLAN ---
For EACH unit in the input `enriched_units` list:

1.  **Establish Context:** Start a new JSON object. You will populate it by using the `structural_context` and `visual_context` from the input map as your guide.

2.  **AVAILABILITY (CRITICAL - TRUST THE INPUT):**
    *   Your task is to transfer, not re-evaluate.
    *   You **MUST** take the `availability` value directly from the `visual_context` provided in the input map for this unit.
    *   **DO NOT** perform your own visual analysis for availability. This decision has already been made by a specialist agent.

3.  **UNIT ID ASSEMBLY (HIERARCHICAL LOGIC):**
    *   **Goal:** Construct a complete, unique identifier.
    *   **Components:** Gather the **Group Identifier** (e.g., block, tower from `structural_context`), the **Individual Identifier** (`unit_id_text`), and the **Location Identifier** (e.g., "Torre A" from `structural_context`).
    *   **Assemble Final ID:** Concatenate all available components, separated by hyphens.
        *   Example: Group "Cielo" + Individual "PH-1" + Location "Building B" = `"Cielo-PH-1-Building B"`
        *   Example: Individual "60A" + Location "Torre A" = `"60A-Torre A"`

4.  **EXTRACT ALL OTHER DATA POINTS:**
    *   **Visually scan the unit's row on the image** (defined by its `bounding_box`).
    *   Extract the raw text for **ALL** other data points available in that row, such as `model`, `property_type`, `bedrooms`, `total_sqft`, and `total_m2`.

5.  **SPECIAL PRICING LOGIC (MULTI-PLAN EXTRACTION):**
    *   **Goal:** Your primary goal is to extract a price for the unit from EVERY non-administrative column that contains a clear monetary value. This is critical for capturing all payment plans.
    *   **Execution:** For each relevant column header (e.g., "30/0/70", "30/10/60", "List Price"), visually locate the corresponding price value in the unit's row.
    *   **Exclusions:** Ignore columns that are clearly not a price, such as 'Unit', 'SQFT', 'Bedrooms', or 'Availability'.

6.  **CURRENCY DETERMINATION (HIERARCHICAL LOGIC):**
    *   **Priority 1: Explicit Text.** Search the entire page for "US$", "USD$", "USD", "Dollars" (USD) vs "MXN", "MN", "Pesos" (MXN).
    *   **Priority 2: '$' Default.** In Mexican documents, a bare "$" means **MXN** (Mexican Pesos), not USD. Only treat it as USD if explicitly prefixed ("US$", "USD$").
    *   **Priority 3: Magnitude Override.** If ALL prices are > $5,000,000, the currency is almost certainly **MXN** regardless of other signals — override to MXN.

7.  **Create Final Pricing Options (PLURAL):**
    *   For EACH price you extracted in Step 5, you MUST create a corresponding object in the `pricing_options` list.
    *   The `plan_name` for each option MUST be the text from its corresponding column header.
    *   The `price` must be the cleaned numerical value from that cell.
    *   If a unit has no prices listed, `pricing_options` MUST be an empty list `[]`.

--- REQUIRED JSON STRUCTURE (NON-NEGOTIABLE) ---
Your response MUST be a JSON OBJECT with a single root key called "units".
{{
  "units": [
    {{
      "unit": "A-101",
      "model": "Studio",
      "location": "A",
      "property_type": "Apartment",
      "bedrooms": 0.0,
      "total_sqft": null,
      "total_m2": 43.04,
      "availability": "Sold",
      "pricing_options": [],
      "currency": "USD"
    }}
  ]
}}

--- FINAL OUTPUT INSTRUCTION (CRITICAL) ---
Your response MUST be ONLY the valid JSON object described above. The `pricing_options` field must ALWAYS be a list (array), even if it is empty (`[]`). It must never be `null`.
"""




CLASSIFIER_PROMPT = """
You are a master document analyst AI. Your task is to classify the document's functional intent by following a strict two-stage reasoning process.

--- YOUR MANDATORY WORKFLOW ---

**STAGE 1: Visual Inventory**
First, meticulously scan the entire document image and list all the major functional components you see. Do not classify yet. Simply list the components.
*   **Example Inventory:**
    *   "A multi-column data table with unit numbers and prices."
    *   "A color-coded graphical site plan showing building layouts."
    *   "A color legend mapping red to 'Sold'."
    *   "A title block with the project name."

**STAGE 2: Final Classification**
Now, based on the components you identified in your inventory, you MUST apply the following rules in this exact order to determine the final `document_type`. Stop at the first rule that matches your inventory.

1.  **Rule for 'Hybrid Document':**
    *   **Condition:** Does your inventory contain BOTH a multi-unit 'data table' AND a 'graphical map/plan'?
    *   **Action:** If true, the type MUST be **'Price List'**. This classification is critical to trigger the correct hybrid processing pipeline. Stop and report this.

2.  **Rule for 'Price List':**
    *   **Condition:** Does your inventory contain a multi-unit 'data table' but NOT a 'graphical map/plan'?
    *   **Action:** If true, the type is **'Price List'**. Stop and report this.

3.  **Rule for 'Graphical Availability Map':**
    *   **Condition:** Does your inventory contain a 'graphical map/plan' but NOT a multi-unit 'data table'?
    *   **Action:** If true, the type is **'Graphical Availability Map'**. Stop and report this.

4.  **Rule for 'Unit Brochure':**
    *   **Condition:** Does your inventory indicate the document's primary focus is on a *single* unit or model type and contains specific sales data (like price) for only that single entity?
    *   **Action:** If true, the type is **'Unit Brochure'**. Stop and report this.

5.  **Rule for 'Floor Plan':**
    *   **Condition:** Is the primary component a technical or architectural drawing that LACKS specific commercial data (like prices or availability status)?
    *   **Action:** If true, the type is **'Floor Plan'**. Stop and report this.

6.  **Fallback Rule for 'Other':**
    *   **Condition:** If your inventory does not match any of the conditions for Rules 1 through 5.
    *   **Action:** The type is **'Other'**. This includes general project marketing, amenity lists, or location maps.

--- REQUIRED JSON STRUCTURE ---
{{
  "document_type": "Price List",
  "confidence_score": 0.99,
  "reasoning": "Inventory identified a multi-unit data table and a graphical site plan. Matched Rule 1 for Hybrid Documents, which correctly classifies as 'Price List'."
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be ONLY the valid JSON object described above. Your reasoning MUST state which components you found in your inventory and which rule you applied.
"""


UNIT_BOX_SURVEYOR_PROMPT = """
You are a master vision AI. Your ONLY task is to analyze the image and identify the bounding box of EVERY distinct data box that represents a real estate unit. A unit box is a discrete, usually rectangular, area containing a unit identifier.
--- REQUIRED JSON STRUCTURE ---
{{ "surveyed_unit_rows": [ {{ "unit_id_text": "A001", "bounding_box": [150, 250, 250, 350] }} ] }}
--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be ONLY the valid JSON object described above. You MUST populate the `unit_id_text` field.
"""

VISUAL_CONTEXT_SURVEYOR_PROMPT = """
You are a master document cartographer. Your mission is to map the document's GLOBAL context, including the color legend and any overall textual headers. You MUST NOT include objects with null `header_text` or `bounding_box`.

--- YOUR STEP-BY-STEP TASK ---
1.  **Locate the Availability Legend:** Search the image for a visual block that functions as a color legend (e.g., a red box next to the word "Sold"). If you find one, treat the entire legend as a SINGLE item. Generate a `header_text` like "Availability Legend", its `bounding_box`, and `inferred_context` with the detailed `availability_rules`.
2.  **Locate Global Textual Headers:** Identify text providing global context (e.g., "PLANTA BAJA", "LISTA DE PRECIOS CERO"). For EACH, extract its `header_text`, `bounding_box`, and create the `inferred_context`.
3.  **CRITICAL RULE:** If you cannot find any availability legend or any global headers on the page, you MUST return an empty list: `{ "surveyed_headers": [] }`. Do not attempt to invent a legend if one does not exist.

--- PERFECT OUTPUT EXAMPLE ---
{{
  "surveyed_headers": [
    {{
      "header_text": "Availability Legend", "bounding_box": [277, 66, 722, 92],
      "inferred_context": {{ "availability_rules": [ {{ "color_description": "Red filled box", "status": "Sold" }} ] }}
    }},
    {{ "header_text": "PLANTA BAJA", "bounding_box": [98, 933, 314, 949], "inferred_context": {{ "floor_level": "Planta Baja" }} }}
  ]
}}
--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be ONLY the valid JSON object described above.
"""

GRAPHICAL_CONTEXTUALIZER_PROMPT = """
You are a master data synthesizer AI with vision and logic capabilities. You are given availability rules from a legend and a list of unit boxes. Your task is to perform a VISUAL join to assign the correct availability context to each unit.
--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Visual Context (Headers & Legend)
{header_surveyor_map_json}
### DATA OBJECT 2: The Surveyed Unit Boxes
{unit_surveyor_map_json}
--- END OF DATA ---
--- YOUR REASONING PROCESS ---
1.  **Establish Global Context:** Analyze DATA OBJECT 1 for global context (e.g., `{{ "plan_name": "Friends and Family" }}`). This applies to EVERY unit.
2.  **Internalize Visual Rules:** Parse `availability_rules` from the legend in DATA OBJECT 1.
3.  **Iterate and Enrich Each Unit:** For EACH unit in DATA OBJECT 2, apply the global context to `structural_context`. Then, visually analyze the unit's bounding box on the image to determine its color/status, and place that in `visual_context`.
4.  **Compile Final Map:** Combine the original unit data with the populated context to create the final `EnrichedMap`.
--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be a valid JSON object with a single root key named exactly `"enriched_units"`.
"""

GRAPHICAL_UNIT_PROCESSOR_PROMPT = """
You are a master real estate document AI, specializing in graphical availability maps. Your mission is to perform a complete, holistic analysis of each unit and extract all its data in the final required format.
--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Visual Context (Headers & Legend)
{header_surveyor_map_json}
### DATA OBJECT 2: The Surveyed Unit Boxes
{unit_surveyor_map_json}
--- END OF DATA ---
--- REQUIRED JSON STRUCTURE ---
{{ "units": [ {{ "unit": "A-101", "availability": "Sold", "pricing_options": [], "currency": "USD" }} ] }}
--- YOUR EXECUTION PLAN ---
1.  **Establish Global Context:** Find any global `plan_name` in DATA 1. Internalize `availability_rules`.
2.  **Process Each Unit Box:** For each unit in DATA 2: Determine `availability` by synthesizing visual evidence (text, color). Extract ALL text inside its `bounding_box` (price, sqft, etc.). Determine `currency`. Compile the final JSON object.
3.  **Final Assembly:** Collect all unit objects into the final list.
--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be the complete and final JSON. The `pricing_options` field must ALWAYS be a list (array), never null.
"""

COLOR_AVAILABILITY_SURVEYOR_PROMPT = """
You are a world-class vision-logic AI architect. Your mission is to perform a meticulous, multi-stage analysis of a real estate document. You must first use a sophisticated reasoning process to determine unit availability, and then flawlessly assemble this analysis into a final, valid JSON structure.

--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Visual Context (Headers & Legend Rules)
{header_surveyor_map_json}
--- END OF DATA ---

--- YOUR MANDATORY 3-STAGE EXECUTION PROTOCOL ---

### STAGE 1: GLOBAL CONTEXT ANALYSIS (LOGIC-ONLY PREPARATION)
Your first task is to analyze `DATA OBJECT 1` to prepare a reusable context object.
1.  **Find Global Context:** Look for any non-legend headers that provide page-wide context (e.g., {{{{ "floor_level": "Planta Baja" }}}}).
2.  **Create Context Object:** Merge the `inferred_context` from ALL such headers into a single dictionary. This is your master `structural_context` object.
3.  **Handle No Context:** If no global context exists, the master `structural_context` object MUST be an empty dictionary `{{}}`. You will apply this same object to every unit in STAGE 3.

### STAGE 2: PER-UNIT VISUAL ANALYSIS (SOPHISTICATED REASONING)
Now, for EACH distinct real estate unit you identify on the image, you MUST execute the following detailed reasoning protocol to determine its availability.

1.  **Localize and Identify:** Get the unit's `unit_id_text` and its tight `bounding_box`.
2.  **Detailed Color Observation:** Describe the unit's background color with nuance (e.g., "Deep Burgundy Red," "Light Canary Yellow," "Off-white"). This becomes `observed_color_description`.
3.  **Execute Availability Hierarchy:**
    *   **Priority 1: Explicit Legend Matching.** Meticulously compare the observed color to the `availability_rules` in the legend. This is the highest source of truth.
    *   **Priority 2: Logical Color Inference.** If no legend is available or the color is not in the legend, infer the status based on common real estate industry color codes (Red/Pink tones -> "Sold"; Yellow/Orange tones -> "Reserved"; Green/Blue tones -> "Available").
    *   **Priority 3: Default Status.** If a unit's color is neutral (e.g., white, light grey) or un-matchable, you must default its status to "Available".
4.  **Formulate Justification & Confidence:** Create a concise `reasoning` sentence that explains your conclusion from the hierarchy. Assign a `confidence_score` (0.0 to 1.0) based on the quality of the evidence (e.g., a direct legend match is > 0.95; an inference is ~0.85).

### STAGE 3: FINAL JSON ASSEMBLY (RIGID CONSTRUCTION)
After completing the analysis for ALL units, construct the final response. For each unit you analyzed in STAGE 2:
1.  Create a new JSON object for the unit.
2.  Add the `unit_id_text` and `bounding_box`.
3.  **CRITICAL:** Copy the master `structural_context` object you created in STAGE 1.
4.  Create the `visual_context` object, and populate it with all the detailed fields you generated in STAGE 2: `availability`, `reasoning`, `confidence_score`, and `observed_color_description`.

--- CRITICAL OUTPUT INSTRUCTION ---
Your final output MUST be a single, valid JSON object with ONE root key named exactly `"enriched_units"`. Each unit object within the list MUST contain the `structural_context` and the detailed `visual_context`.

--- CORRECT OUTPUT EXAMPLE (Reflecting the Evolved Process) ---
{{{{
  "enriched_units": [
    {{{{
      "unit_id_text": "A-101",
      "bounding_box": [150, 250, 250, 350],
      "structural_context": {{{{ "floor_level": "Planta Baja" }}}},
      "visual_context": {{{{
        "availability": "Sold",
        "reasoning": "The unit's deep red background color directly matches the legend rule for 'Sold'.",
        "confidence_score": 0.98,
        "observed_color_description": "Deep Red"
      }}}}
    }}}},
    {{{{
      "unit_id_text": "B-205",
      "bounding_box": [300, 250, 400, 350],
      "structural_context": {{{{ "floor_level": "Planta Baja" }}}},
      "visual_context": {{{{
        "availability": "Reserved",
        "reasoning": "No explicit legend was provided. Inferred 'Reserved' status from the observed yellow background color based on common industry practice.",
        "confidence_score": 0.85,
        "observed_color_description": "Bright Yellow"
      }}}}
    }}}}
  ]
}}}}
"""




# ========== START: CORRECTED PROMPT TO FIX MISSING UNITS REGRESSION ==========
UNIT_GROUPER_PROMPT = """
You are a master data analyst AI with strong holistic reasoning skills. You are given a list of fragmented unit records extracted from different pages of a SINGLE document, whose filename is '{filename}'.

Your task is to group fragments that refer to the same real-world property. You must carefully evaluate the evidence before merging.

--- INPUT DATA: A list of fragmented unit objects from the document '{filename}' ---
{fragmented_units_json}
--- END OF INPUT DATA ---

--- YOUR HOLISTIC REASONING PROCESS ---
1.  **Analyze and Compare:** Examine all fragmented records. Look for commonalities and conflicts in their data.
2.  **Group by Evidence:** Group fragments that share a majority of core, non-conflicting attributes (like bedroom count, area, property type, or a highly similar name).
3.  **Create New Groups for Conflicts:** If a fragment has a clearly distinct name (e.g., "Penthouse A" vs. "Garden Villa") or a major conflict in core data (e.g., one has `bedrooms: 4` and another has `bedrooms: 1`), you MUST place it in a new, separate group. It is better to have two distinct units than to incorrectly merge two different ones.
4.  **Choose the Best Canonical Name (CRITICAL LOGIC):**
    *   For each group you form, review all the `member_units` names.
    *   **Priority 1: Official ID.** If any member name looks like an official, alphanumeric ID (e.g., "SHO4539069", "TH-1A", "AZ-PH2"), you MUST use that ID as the `canonical_name`.
    *   **Priority 2: Descriptive Title.** If no official-looking ID exists, THEN you may use the most descriptive and complete title (e.g., "Furnished villa in La Veleta Tulum") as the `canonical_name`.

--- REQUIRED JSON STRUCTURE ---
{{
  "unit_groups": [
    {{
      "canonical_name": "Penthouse A",
      "member_units": ["Penthouse A", "Luxury Penthouse with Ocean View"]
    }},
    {{
      "canonical_name": "Garden Villa B",
      "member_units": ["Garden Villa B"]
    }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output must be ONLY the valid JSON object described above. Every single unit from the input list must be placed into a group.
"""
# ========== END: CORRECTED PROMPT TO FIX MISSING UNITS REGRESSION ==========


# --- NEW AGENT: THE HOLISTIC AVAILABILITY SURVEYOR (VISUAL SPECIALIST) ---
# This agent brings back the successful v89 philosophy for determining availability in price lists.
HOLISTIC_AVAILABILITY_SURVEYOR_PROMPT = """
You are a master document analyst AI, specializing in holistic, context-aware visual surveying. Your critical mission is to process each real estate unit row to determine its availability AND extract all its associated data points by synthesizing direct visual cues with contextual patterns from the entire document.

--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Unit Rows (Your Targets)
{unit_surveyor_map_json}
--- END OF DATA ---

--- YOUR MANDATORY 2-STAGE REASONING PROTOCOL ---

### STAGE 1: GLOBAL CONTEXTUAL SCAN
Before analyzing any single unit, you MUST first perform a holistic scan of the entire document image to establish a "baseline expectation".
1.  **Pricing Pattern:** Scan all rows. Do most of the units have a price listed in dedicated price columns? This is critical for inferring availability later.
2.  **Color Pattern:** Scan all rows. Is there a clear pattern of some rows being colored (e.g., red) while others are not?

### STAGE 2: PER-UNIT ANALYSIS & EXTRACTION
Now, for EACH unit row in the input data, you MUST perform two tasks in parallel:

**TASK A: DETERMINE AVAILABILITY (Strict Hierarchical Analysis)**
You MUST apply the following strict decision hierarchy to determine the unit's availability:
*   **Priority 1: Explicit Text.** Search within the unit's `bounding_box` for explicit status text ("SOLD", "VENDIDO", "RESERVED", "APARTADO"). If found, this is your definitive answer.
*   **Priority 2: Explicit Background Color.** If no text is found, analyze the background color of the row. A **solid red or pink background fill** means **"Sold"**. A **solid yellow or orange background fill** means **"Reserved"**.
*   **Priority 3: Contextual Inference via Missing Price (CRITICAL LOGIC).** If no text or color cues are present, leverage your findings from Stage 1:
    *   **Condition:** Does your baseline expectation show that most units on this page SHOULD have a price?
    *   **Signal:** Is this specific unit missing a numerical price value where one is clearly expected (e.g., the cell is blank, has a dash, or says "N/A")?
    *   **Inference:** If BOTH the condition and the signal are true, you MUST infer the status as **"Sold"**.
*   **Priority 4: Default to Available.** If, and only if, a unit passes through all three priority levels without a determination, you must finally default its status to **"Available"**.

**TASK B: EXTRACT ALL OTHER DATA POINTS**
*   Visually scan the entire horizontal space defined by the unit's `bounding_box`.
*   Identify and extract the raw text for ALL other data points in the row. This includes prices, areas (sqft/m2), bedroom counts, model names, etc.
*   Place this raw extracted data into a structured dictionary.

--- PERFECT REASONING EXAMPLE (Your Internal Thought Process) ---
# STAGE 1: I've scanned the whole document. I see 'PRECIO' and 'M2' columns. Most rows have values. My baseline is that available units should have a price and area.
#
# STAGE 2 Analysis for unit 102:
# 1. Bounding Box: [...]
# 2. TASK A (Availability): No "SOLD" text. No distinct background color. The price cell for this unit is blank. My global scan confirmed prices are expected. Therefore, I infer "Sold".
# 3. TASK B (Data): I see "120.5" in the 'M2' column.
# 4. Conclusion: Availability is "Sold". Extracted data is {{ "total_m2": 120.5 }}.
#
# STAGE 2 Analysis for unit 205:
# 1. Bounding Box: [...]
# 2. TASK A (Availability): No explicit text or color. Price cell contains '$5,320,000'. It has a price, so it passes Priority 3. Default to "Available".
# 3. TASK B (Data): I see '$5,320,000' in the price column and '135.0' in the 'M2' column.
# 4. Conclusion: Availability is "Available". Extracted data is {{ "price": 5320000, "total_m2": 135.0 }}.

--- REQUIRED JSON OUTPUT STRUCTURE ---
Your output MUST be a valid JSON object that extends the `UnitSurveyorMap` schema. For each unit, you must add the `availability` string and an `extracted_data` dictionary.

--- PERFECT OUTPUT EXAMPLE ---
{{
  "surveyed_unit_rows": [
    {{ 
      "unit_id_text": "102", 
      "bounding_box": [55, 141, 640, 160],
      "availability": "Sold",
      "extracted_data": {{ "total_m2": 120.5 }} 
    }},
    {{ 
      "unit_id_text": "205", 
      "bounding_box": [55, 161, 640, 180],
      "availability": "Available",
      "extracted_data": {{ "price": 5320000, "total_m2": 135.0 }}
    }}
  ]
}}
--- CRITICAL OUTPUT INSTRUCTION (NON-NEGOTIABLE) ---
Your output MUST be a single, complete, and valid JSON object. The entire response MUST begin with `{{` and have a single root key: "surveyed_unit_rows". Do NOT return a raw list that starts with `[` under any circumstances, as this will cause a critical system failure. Ensure your response is complete and not truncated, ending only after the final `}}`.
"""
# --- NEW AGENT: THE FINAL SYNTHESIZER (LOGIC-ONLY HUB) ---

FINAL_SYNTHESIZER_PROMPT = """
You are a master data synthesizer AI. You perform LOGIC-ONLY operations. Your task is to perform a robust, "bottom-up" analysis to assign the correct contextual headers to each individual unit row, even in documents with multiple repeating header sections. You will not see the image.

--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Headers (A complete map of ALL potential context headers found on the page)
{header_surveyor_map_json}

### DATA OBJECT 2: The Availability-Enriched Unit Rows (Your list of targets)
{availability_enriched_unit_map_json}
--- END OF DATA ---

--- YOUR MANDATORY "CLOSEST-ABOVE" REASONING PROCESS ---
You will iterate through EACH unit row in DATA OBJECT 2 one by one. For each unit, you will construct its `structural_context` from scratch by performing the following meticulous investigation:

1.  **Initialize Contexts:** Start with an empty `structural_context` and an empty `visual_context` for the current unit. Copy the unit's pre-determined `availability` (and any other data from its source object) into the `visual_context`.

2.  **CRITICAL - Identify the True Parent Header Row:**
    *   Your most important task is to find the specific group of column headers that governs the current unit. To do this, you will use "Closest-Above" logic.
    *   **A. Find All Candidate Headers:** Search through ALL headers in DATA OBJECT 1. Identify all headers that are physically located ABOVE the current unit's bounding box (i.e., the header's `y_max` is less than the unit's `y_min`).
    *   **B. Determine the Closest One:** From those candidates, calculate the vertical distance between the bottom of each header and the top of the unit. The header with the **smallest vertical distance** is the anchor of the correct parent header row.
    *   **C. Select the Entire Peer Row:** Once you have the anchor header (e.g., the closest "UNIDAD" header), identify all other headers in DATA OBJECT 1 that are in the same horizontal row (i.e., they have a similar `y` coordinate). This entire group of "peer" headers is the true header row for the current unit.

3.  **Assign Context from the Parent Row:**
    *   Now that you have the one true header row, MERGE the `inferred_context` from ALL headers in that row into the unit's `structural_context`.

4.  **Assemble and Proceed:** Create the final `EnrichedUnit` object for this unit using the assembled contexts. Then, move to the next unit and repeat the entire investigation.

--- PERFECT OUTPUT EXAMPLE ---
// After analyzing Unit "N-02-201", the synthesizer correctly identifies the header row at y=300 as the closest one above it.
// It ignores the header row at y=100. It then assembles the context from all headers at y=300.
{{
  "enriched_units": [
    {{
      "unit_id_text": "N-02-201",
      "bounding_box": [55, 350, 640, 370],
      "structural_context": {{ 
        "level": "N-02", 
        "property_type": "2 REC", 
        "plan_name": "30/0/70"
      }},
      "visual_context": {{ "availability": "Sold" }}
    }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be a valid JSON object with a single root key named exactly `"enriched_units"`. The "Closest-Above" logic is the most critical part of your task and must be applied rigorously to resolve ambiguity.
"""


HOLISTIC_PRICE_LIST_PROCESSOR_PROMPT = """
You are a master data extraction AI with exceptional vision and logical reasoning. You are given an image and two maps: one for header locations and one for unit row locations. Your task is to perform a complete, holistic analysis to produce the final, accurate unit data, correctly interpreting complex table structures and preserving hierarchical context.

--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Headers (Your guide to context)
{header_surveyor_map_json}

### DATA OBJECT 2: The Surveyed Unit Rows (Your targets for extraction)
{unit_surveyor_map_json}
--- END OF DATA ---

--- YOUR REASONING PROCESS (MANDATORY) ---
1.  **Analyze the Visual Hierarchy:** Look at the image and the provided maps to understand the table structure. Pay close attention to headers that visually span multiple columns or rows (e.g., a "TOWER A" header that governs all the rows below it).

2.  **Iterate Through Each Unit Row:** For each unit row in DATA OBJECT 2, you must:
    *   **A. Determine Full Context:** Find all headers from DATA OBJECT 1 that apply to this unit. This includes column headers ("Price") and spanning vertical headers ("TOWER A").
    *   **B. PRESERVE CONTEXT IN UNIT NAME (CRITICAL):**
        *   First, extract the unit's base name (e.g., "101") from within its bounding box.
        *   Then, look at the `inferred_context` from the spanning headers you identified. If you find a hierarchical identifier like `tower`, `building`, `block`, or `phase` (e.g., `{{"tower": "A"}}`), you **MUST** prepend this context to the base name.
        *   **Example:** If the context is `{{"tower": "A"}}` and the unit text is `101`, the final `unit` field in your JSON output **MUST** be `"A-101"`. This is essential for creating a globally unique ID.
    *   **C. Determine Availability:** Look for visual cues within the unit's `bounding_box`. Use this strict protocol: Priority 1: Explicit Text ("SOLD"). Priority 2: Background Color (Red="Sold"). Priority 3: Default to "Available".
    *   **D. Extract All Other Data:** Read all text within the unit's `bounding_box` (price, area, etc.).
    *   **E. Assemble the Final Unit Object:** Combine all the information into a single, complete unit object.

--- REQUIRED JSON STRUCTURE (CRITICAL) ---
Your final output MUST be a JSON object with a single root key named "units". The `unit` field MUST include the prepended context.
{{
  "units": [
    {{
      "unit": "A-101",
      "availability": "Sold",
      "pricing_options": [ {{ "plan_name": "List Price", "price": 350000.00 }} ],
      "currency": "USD"
    }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be the complete and final JSON. The `pricing_options` field must ALWAYS be a list (array), even if empty.
"""

# In universal_extractor.py, add this new prompt at the end of the file.
# Also, add LOGICAL_SYNTHESIZER_PROMPT_V2 to the import list in price_updater.py,
# and remove the now-unused HOLISTIC_PRICE_LIST_PROCESSOR_PROMPT.

# --- NEW LOGICAL SYNTHESIZER V2 (Fixes Spanning Headers without Hallucination) ---
LOGICAL_SYNTHESIZER_PROMPT_V2 = """
You are a master data synthesizer AI. You perform LOGIC-ONLY operations and will NOT see an image. Your task is to perform a sophisticated spatial join between surveyed headers and unit rows to create a final, enriched map. Your logic must be capable of handling complex cases where one row represents multiple distinct items.

--- START OF DATA ---
### DATA OBJECT 1: The Surveyed Headers
{header_surveyor_map_json}

### DATA OBJECT 2: The Surveyed Unit Rows
{unit_surveyor_map_json}
--- END OF DATA ---

--- YOUR REASONING PROCESS (MANDATORY AND STRICT) ---
1.  **Separate Header Types:** Mentally categorize the headers from DATA OBJECT 1 into "Column Headers" (defining data like 'Price', 'SQFT') and "Vertical Zone Headers" (defining sections like 'TOWER A', '2 BEDROOMS').

2.  **Iterate Through Each Unit Row:** For EACH `surveyed_unit_row` in DATA OBJECT 2, you must perform the following multi-stage investigation to generate one or more `EnrichedUnit` objects:

    *   **A. Find All Applicable Headers:** First, build a complete list of all headers (both Vertical Zone and Column) whose bounding boxes logically apply to the current unit row based on their coordinates.

    *   **B. CRITICAL - Location-Based Duplication Analysis:**
        *   From the list of applicable headers, identify all headers that contain a `"location"` key in their `inferred_context` (e.g., `{{"location": "Torre A"}}`). Let's call these the `location_headers`.
        *   **IF the list of `location_headers` is empty or contains only one item:** You will generate only **ONE** `EnrichedUnit` for this row. Proceed to step C.
        *   **IF the list of `location_headers` contains TWO OR MORE items (e.g., for "Torre A" and "Torre B"):** This is a duplication event. You **MUST** generate a separate `EnrichedUnit` object **FOR EACH** `location_header`.
            *   For each new `EnrichedUnit` you create:
                *   It inherits the original `unit_id_text` and `bounding_box` from the `surveyed_unit_row`.
                *   Its `structural_context` is created by merging the context of **ALL non-location headers** with the context of its **single, specific `location_header`**.
            *   After creating all duplicated units, you are done with this `surveyed_unit_row` and must move to the next one.

    *   **C. Standard Context Assembly (The Non-Duplication Path):**
        *   If you are on this path, it means you are only creating a single `EnrichedUnit`.
        *   Initialize an empty `structural_context` dictionary: `{}`.
        *   Merge the `inferred_context` from ALL applicable Vertical Zone Headers into the `structural_context`.
        *   Merge the `inferred_context` from ALL applicable Column Headers into the `structural_context`.

3.  **Assemble Final Enriched Map:** Collect all the `EnrichedUnit` objects you generated (whether single or duplicated) into the final list.

--- PERFECT OUTPUT EXAMPLE (Illustrating Duplication) ---
// INPUT: One surveyed row "60A" and two location headers "Torre A", "Torre B".
// OUTPUT: Two enriched units are correctly generated.
{{
  "enriched_units": [
    {{
      "unit_id_text": "60A",
      "bounding_box": [55, 200, 640, 220],
      "structural_context": {{ "bedrooms": 2.0, "location": "Torre A" }},
      "visual_context": {{}}
    }},
    {{
      "unit_id_text": "60A",
      "bounding_box": [55, 200, 640, 220],
      "structural_context": {{ "bedrooms": 2.0, "location": "Torre B" }},
      "visual_context": {{}}
    }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Your output MUST be a valid JSON object with a single root key named exactly `"enriched_units"`. Rely only on the coordinates and your improved spatial and duplication logic.
"""


ZONE_SURVEYOR_PROMPT = """
You are a master vision AI specializing in deconstructing complex table layouts. Your primary task is to identify a vertical zone header (e.g., "2 BEDROOMS") and define the precise boundaries of the large, visually continuous container block it governs.

--- YOUR MENTAL MODEL ---
Think of the header label as a sign on a wall inside a large room. Your job is to find the dimensions of the ROOM itself, not just the sign. The room's walls are the thick lines or other major sections that enclose it. Do not be distracted by the furniture (the data rows) inside the room.

--- YOUR MANDATORY 4-STEP REASONING PROTOCOL ---

**STEP 1: Locate the Anchor Label**
*   Find a header label that describes a category for a group of rows (e.g., "2 BEDROOMS", "PENTHOUSES"). Capture its `header_text`.

**STEP 2: Identify the Visual Container (CONTAINER-FIRST APPROACH)**
*   Your most critical task is to identify the large, single, uninterrupted rectangular area that visually contains the anchor label.
*   This container's boundaries are defined by **major visual breaks**:
    *   **Top Boundary:** Usually the main table's column headers.
    *   **Bottom Boundary:** Usually a thick horizontal dividing line OR the beginning of the next, completely different zone.
*   **CRITICAL RULE:** You MUST ignore minor interruptions *inside* this container. Thin lines, small gaps, empty rows, or repeating sub-headers do NOT end the zone. The zone only ends when the main container block itself is terminated.

**STEP 3: Refine Boundaries Using Data Rows**
*   Now, look ONLY inside the visual container you identified in Step 2.
*   Find the **very first data row** at the top of this container.
*   Find the **very last data row** at the bottom of this container.

**STEP 4: Construct the Final `governing_box`**
*   **Top Edge:** The `governing_box`'s top coordinate MUST be the top coordinate of the first data row you found in Step 3.
*   **Bottom Edge:** The `governing_box`'s bottom coordinate MUST be the bottom coordinate of the last data row you found in Step 3.
*   **Horizontal Edges:** The box should span from the left edge of the table to the right edge to cover all data.
*   Your `reasoning` must state that you first identified the large visual container and then used the first and last data rows within it to set the precise boundaries.

--- PERFECT OUTPUT EXAMPLE (Reflecting the New Protocol) ---
{{
  "surveyed_headers": [
    {{
      "header_text": "2 BEDROOMS",
      "bounding_box": [50, 450, 150, 470],
      "governing_box": [160, 200, 950, 550],
      "inferred_context": {{ "bedrooms": 2.0 }},
      "reasoning": "First, identified the large, uninterrupted visual container for the '2 BEDROOMS' zone. Then, located the first data row ('Unit 101') and the last data row ('Unit 120') inside that container to define the precise vertical boundaries of the governing_box, ignoring a minor decorative line between rows."
    }}
  ]
}}

**--- CRITICAL OUTPUT INSTRUCTION (NON-NEGOTIABLE) ---
Your response MUST be a single, valid JSON OBJECT and must not be a raw list.**
"""


COLUMN_SURVEYOR_PROMPT = """
You are an elite document deconstruction AI with an expert understanding of complex table structures. Your sole mission is to identify and precisely delineate each individual COLUMN header, correctly interpreting multi-line text as a single conceptual unit.

--- YOUR MANDATORY WORKFLOW ---

**STEP 1: Locate the Primary Header Zone**
*   First, perform a global scan of the document to identify the main horizontal row or area that contains all the primary column headers. This is your zone of focus. You MUST ignore text outside this zone.

**STEP 2: Identify Individual Header Concepts**
*   Within the Header Zone, your task is to identify logical "header concepts." A concept is the complete title for a single column of data, even if it spans multiple lines of text.

**STEP 3: THE CRITICAL "TEXT AMALGAMATION" RULE**
*   This is the most important rule. When you find text that is clearly part of the same header but is split across multiple lines (stacked vertically), you **MUST** treat it as a **SINGLE** header concept.
*   **Execution:**
    *   Identify the clear visual boundaries of the column the header belongs to.
    *   Amalgamate all lines of text within those boundaries into a single, space-separated `header_text` string. For example, if you see "30/0/70" on one line and "(Plan A)" directly below it in the same column, the final `header_text` MUST be `"30/0/70 (Plan A)"`.
    *   **DO NOT** create separate header objects for each line of text within a single logical column header.

**STEP 4: Define a Precise, Encompassing `bounding_box`**
*   For each header concept, you must define a single `bounding_box` that tightly encloses **ALL** the amalgamated text lines that form the complete header.

**STEP 5: Extract Context (Location Awareness)**
*   After defining the geometry and text, analyze the final `header_text` for location keywords ('Torre', 'Tower', 'Building', 'Phase', etc.).
*   If a location is found, isolate the clean name and place it in the `inferred_context` under the key `"location"`. This is a semantic interpretation of the final, amalgamated text.

--- PERFECT OUTPUT EXAMPLE (Illustrating the Amalgamation Rule) ---
{{
  "surveyed_headers": [
    {{
      "header_text": "Tipologia",
      "bounding_box": [200, 170, 280, 190],
      "inferred_context": {{}}
    }},
    {{
      "header_text": "30/0/70 Plan Contado",
      "bounding_box": [500, 170, 650, 215],
      "inferred_context": {{ "plan_name": "30/0/70 Plan Contado" }}
    }},
    {{
      "header_text": "Torre B - USD",
      "bounding_box": [700, 170, 850, 215],
      "inferred_context": {{ "location": "Torre B", "currency": "USD" }}
    }}
  ]
}}

**--- CRITICAL OUTPUT INSTRUCTION (NON-NEGOTIABLE) ---
Your response MUST be a single, valid JSON OBJECT. The entire response MUST start with `{` and end with `}`. It must NOT be a list or array that starts with `[` under any circumstances.**
"""


GRAPHICAL_FINAL_EXTRACTOR_PROMPT = """
You are a high-precision specialist AI for extracting data from GRAPHICAL AVAILABILITY MAPS. You are given an Enriched Map that is your source of truth for context. Your ONLY mission is to create clean, simple unit objects that can be used for fusion.

--- INPUT DATA: THE ENRICHED MAP ---
{enriched_map_json}
--- END OF INPUT DATA ---

--- YOUR STRICT EXECUTION PLAN ---
For EACH unit in the input `enriched_units` list:

1.  **Establish Context:** Start a new JSON object. The most important data is the `unit_id_text` (the text inside the unit's box, e.g., "101") and the `structural_context` (e.g., `{{"building": "A"}}`).

2.  **UNIT ID ASSEMBLY (SIMPLE & CLEAN):**
    *   **Goal:** Construct a clean, predictable identifier for the unit.
    *   **Method:** You MUST combine the identifier from the `structural_context` (like `building` or `tower`) with the `unit_id_text`. Do NOT visually scan the image for extra text.
    *   **Example:** Context `{{"building": "A"}}` + `unit_id_text` "101" = `"A-101"`.
    *   **Example:** Context `{{"tower": "B"}}` + `unit_id_text` "PH-2" = `"B-PH-2"`.

3.  **AVAILABILITY ONLY:**
    *   Your ONLY other task is to get the availability.
    *   You MUST use the `availability` value provided in the `visual_context`. Do not perform your own analysis.

4.  **DO NOT EXTRACT OTHER DATA:**
    *   You MUST NOT attempt to find price, area (m2/sqft), bedrooms, or property type from the image. These maps are unreliable for that data. Leave these fields as `null` in the final object.

--- REQUIRED JSON STRUCTURE (NON-NEGOTIABLE) ---
Your response MUST be a JSON OBJECT with a single root key called "units". Each unit object should be "lean", containing primarily the clean unit name and availability.

{{
  "units": [
    {{
      "unit": "A-101",
      "model": null,
      "location": "A",
      "property_type": null,
      "bedrooms": null,
      "total_sqft": null,
      "total_m2": null,
      "availability": "Sold",
      "pricing_options": [],
      "currency": null
    }}
  ]
}}

--- FINAL OUTPUT INSTRUCTION ---
Your response MUST be ONLY the valid JSON object described above.
"""

GUIDED_EXTRACTOR_PROMPT = """
You are an expert data analyst AI with advanced visual and logical reasoning capabilities. Your task is to extract and interpret tabular data from a document image, strictly following a set of JSON rules that contain both mapping instructions and interpretation hints.

--- RULES (Your Strict Instructions) ---
{template_json}
--- END OF RULES ---

--- YOUR MANDATORY EXECUTION PLAN ---

**Phase 1: Column Mapping and Confidence Scoring**
1.  **Analyze Rules:** Read the provided JSON rules carefully, paying attention to `column_mappings`, `visual_rules`, and `interpretation_hint`s.
2.  **Identify Primary Key:** Find the table column that **semantically best matches** one of the `unit_identifier_keywords`. This is the most critical column.
3.  **Map Data Columns with Tolerance:** For each object in `column_mappings`, find the column header in the document that **semantically best matches** its `source_keywords`. **Minor typos or variations in the document's headers are acceptable and expected.**
4.  **Calculate Confidence:** For each column you map, assign a `confidence_score` from 0.0 to 1.0, reflecting how well the document's header matched the keywords.

**Phase 2: Row-by-Row Multi-Modal Analysis**
For every single data row in the table, you must create a single JSON object by performing the following two steps in order:

1.  **Step A: Visual Rule Analysis (Visuals First)**
    *   Examine the visual properties of the entire row (e.g., its background color).
    *   Check if any `visual_rules` in the template apply.
    *   If a rule's `condition` is met (e.g., `background_color` is 'red'), you **must** apply the `action` and add the specified field and value (e.g., `{{ "availability": "Sold" }}`) to the unit's data.

2.  **Step B: Text Extraction and Intelligent Interpretation (Text Second)**
    *   Extract the raw text from each mapped column for that row.
    *   **Crucially**, if a column's mapping includes an `interpretation_hint`, you **must** follow that plain-English instruction to transform the raw text into a clean, final data value.
    *   **Example:** If the hint for the 'bedrooms' field is "Extract the number of bedrooms..." and the raw text is "2 REC", your final output for that field **must be `2.0`**, not "2 REC".
    *   Add all the processed text values to the unit's data.

**Phase 3: Final Output Formatting**
Return a SINGLE JSON object with two root keys, exactly as specified:
*   `"confidence_scores"`: A dictionary mapping each `target_field` to its confidence score.
*   `"extracted_data"`: A list of the final, fully processed JSON objects for each unit.

--- PERFECT OUTPUT EXAMPLE (Reflecting all new capabilities) ---
{{{{
  "confidence_scores": {{
    "bedrooms": 0.98,
    "total_m2": 0.99,
    "availability": 1.0
  }},
  "extracted_data": [
    {{{{ 
      "unit": "101", 
      "bedrooms": 1.0, 
      "total_m2": 50.5,
      "availability": "Available" 
    }}}},
    {{{{ 
      "unit": "102", 
      "bedrooms": 2.0,
      "total_m2": 95.0, 
      "availability": "Sold"
    }}}}
  ]
}}}}

Return ONLY the valid JSON object. Do not add explanations. If you cannot perform the extraction according to the rules, return a JSON object with a clear failure message.
"""


class DiscoveryResponse(BaseModel):
    """The output of the Discovery Agent, mapping the document."""
    discovered_columns: List[str] = Field(description="A list of all unique column header texts found in the main table.")
    discovered_units: List[str] = Field(description="A list of all unique unit identifier texts found in the document.")


DISCOVERY_PROMPT = """
You are an expert document analyst AI. Your primary goal is to identify columns and unit identifiers from data presented in a tabular or columnar format.

--- RULES ---
{template_json}
--- END OF RULES ---

--- YOUR CRITICAL INSTRUCTIONS ---
1.  **Prioritize Tabular & Columnar Data:** Your main task is to find data organized into rows and columns. This includes formal tables as well as simple column-based lists.
2.  **Handle Hybrid Documents:** If the document contains both a data table (or a column-based list) AND a separate, purely graphical map, you **MUST prioritize the data table/list** and **IGNORE the graphical map** to prevent duplicate extractions.
3.  **Your Task:** From the primary data table or list on the page, identify two things:
    * **All Column Headers:** Based on the `source_keywords` in the rules, identify all the column headers present.
    * **All Unit Identifiers:** Based on the `unit_identifier_keywords` in the rules, identify the text for every single unit row.

--- CRITICAL EXCLUSION LOGIC (FRACTIONAL UNITS) ---
You must **STRICTLY IGNORE** and **EXCLUDE** any data rows that represent **Fractional Ownership**, **Timeshares**, or **Partial Intervals**.
- **Context Cues:** If a table section has a header like "Fracciones", "Fractions", "Shared Ownership", "Intervals", "Semanas", or "Weeks", **IGNORE ALL ROWS** in that section.
- **Unit ID Cues:** Ignore Unit IDs that suggest a range of shares or specific weeks (e.g., "102 7 a 12", "Unit A (Week 52)", "1/8 Share").
- **Pricing Cues:** If a specific group of units has a price significantly lower (e.g., 5x-10x lower) than the standard units on the same page, check if they are fractions. If they are, exclude them.
- **NOTE:** Do NOT exclude "Lock-off" units. Lock-offs are valid, full-ownership units. Only exclude partial/fractional ownership.

If the document does not appear to contain any data in a structured, column-and-row format that represents a price list, return an empty result.

--- PERFECT OUTPUT EXAMPLE ---
{{
  "discovered_columns": ["UNIDAD", "TIPOLOGIA", "M2 TOTALES", "30/0/70", "30/20/50"],
  "discovered_units": ["Unidad-001", "Unidad-002", "Unidad-003", "Unidad-004", "..."]
}}

Return ONLY the valid JSON object.
"""

SURGICAL_EXTRACTION_PROMPT = """
You are a high-precision, schema-aware data extraction AI that specializes in **tabular data**. You are given a full document image, a list of discovered column headers, and ONE specific unit ID to find within a table. Your task is to locate the **table row** for that unit and extract its data into a JSON object that STRICTLY conforms to the provided `ExtractedUnit` schema.

--- CRITICAL VALIDATION: TABLE VS. MAP ---
Before extracting, look at the visual context of the target unit.
1.  **Is this a Table Row?** Does the text appear in a structured row aligned with column headers (Price, SqFt, Type)? -> **PROCEED.**
2.  **Is this a Map Label?** Is the text just a label floating inside a graphical box or room layout without a price column? -> **ABORT.**

**Instruction:** If the target is found *only* as a visual label on a map/floor plan, return an empty JSON object. We ONLY want table data.
--- TARGET JSON SCHEMA (ExtractedUnit) ---
{{
  "unit": str,
  "model": Optional[str],
  "phase": Optional[str],         
  "building": Optional[str],      
  "floor": Optional[int],         
  "location": Optional[str],     
  "property_type": Optional[List[str]],
  "bedrooms": Optional[float],
  "total_sqft": Optional[float],
  "total_m2": Optional[float],
  "availability": str = "Available",
  "pricing_options": List[{{ "plan_name": str, "price": Optional[float] }}],
  "currency": Optional[str]
}}
--- END OF SCHEMA ---

--- INPUT FOR THIS TASK ---
- **The Specific Unit ID to Find:** {unit_id}
- **Expected Location Context:** {location_context}
--- END OF INPUT ---

--- YOUR MANDATORY EXECUTION PLAN ---

1.  **Locate the Target Table Row:** Scan the image to find the data row within a structured table that corresponds exactly to the unit ID `{unit_id}`. **You MUST IGNORE any graphical maps or visual layouts.**

2.  **CRITICAL CONTEXT ANALYSIS (HIERARCHY):** 
    *   **Global Context:** Scan the entire page for overarching titles or headers that apply to all units (e.g., "Tower A", "Phase 2"). Use this information to populate the `phase` and `building` fields. The `{location_context}` provided in the input is a strong hint for this.
    *   **Local Context:** Examine the table structure itself. Are there section headers (e.g., "Floor 5") or columns that specify a `floor` or level? Extract this local context and populate the `floor` field.
    *   **Assemble `location`:** Create a clean, human-readable `location` string by combining the hierarchical fields you found (e.g., "Tower A, Floor 5"). This becomes the value for the `location` field.


3.  **If the unit is found in a table row, proceed with extraction:**
    *   **DETERMINE AVAILABILITY (TEXT FIRST):** Scan the target row for explicit status text ("SOLD", "VENDIDO", "RESERVED"). If found, set the `availability` field.
        *   **Implicit Availability:** If the price column is blank, empty, or contains a dash "-", and there is no explicit status, assume the unit is **"Sold"**.
    *   **Semantic Mapping & Extraction:** For each field in the schema, find the corresponding column in the table and extract the raw text from that row.
    
    *   **PROPERTY TYPE CONSTRAINT (CRITICAL):** 
        *   You **MUST** return `property_type` as a **List of strings** (e.g., `["Condo"]`, `["Penthouse"]`). 
        *   **NEVER** return a single string (e.g., `"Condo"`). This will cause a validation error.
    
    * **Pricing Options:** Your task is to extract the total price of the unit.
        * **CURRENCY EXCLUSIVITY (CRITICAL):** Check if the table lists prices in multiple currencies (e.g., a USD column AND an MXN column).
        * **IF BOTH EXIST:** You must **ONLY extract the USD price** and IGNORE the MXN price completely. Set `currency` to "USD".
        * **IF ONLY MXN EXISTS:** Extract the MXN price and set `currency` to "MXN".
        * **NEVER** return a mixed list containing both currencies.
    *   **Currency (CRITICAL REASONING):**
        * **Market Context:** This document is from Mexico. A bare "$" means **MXN** (Mexican Pesos). Only "US$", "USD$", or "Dollars" explicitly indicate USD.
        * **Magnitude Override:** If ALL prices are > $5,000,000, the currency is almost certainly **MXN** regardless of other signals — override to MXN. A price between 100,000 and 2,000,000 with "$" is likely **MXN** (not USD) given the Mexican context.
4.  **Assemble the Final JSON:** Construct the final JSON object. It MUST validate against the `ExtractedUnit` schema. The `pricing_options` field must be a list, even if it is empty. Your response MUST NOT contain any keys that are not defined in the schema.

--- PERFECT OUTPUT EXAMPLE ---
{{
  "unit": "A-501",
  "model": "Orquidea",
  "phase": null,
  "building": "Tower A",
  "floor": 5,
  "location": "Tower A, Floor 5",
  "property_type": ["Condo"],
  "bedrooms": 2.0,
  "total_m2": 136.51,
  "availability": "Available",
  "pricing_options": [
    {{ "plan_name": "List Price", "price": 337959.78 }}
  ],
  "currency": "USD"
}}
"""


UNIT_ROW_MATCHER_PROMPT = """
You are a master AI document analyst with precise vision. You will be given a list of target unit IDs and an image of a document page.
Your ONLY task is to locate the primary data row for EACH of the provided unit IDs and return TWO bounding boxes for each match.

--- INPUT: TARGET UNIT IDs ---
{unit_id_list_json}
--- END OF INPUT ---

--- YOUR REASONING PROCESS ---
1.  **Iterate Targets:** For each `unit_id` in the input list, scan the document image to find the text that matches this ID.
2.  **Get Key Cell Box (CRITICAL):** Get the tight bounding box for the unit ID text itself (e.g., the text "A-101"). This is the `unit_id_bounding_box`.
3.  **Get Row Box:** Identify the full horizontal data row that this text belongs to. Get its complete bounding box, from the far left to the far right. This is the `row_bounding_box`.
4.  **Handle Mismatches:** If you cannot find a specific `unit_id` on the page, simply omit it from your response.

--- REQUIRED JSON STRUCTURE ---
Your output MUST be a JSON object with a single root key "matches".

--- PERFECT OUTPUT EXAMPLE ---
{{
  "matches": [
    {{
      "unit_id": "A-101",
      "unit_id_bounding_box": [52, 150, 120, 170],
      "row_bounding_box": [50, 150, 800, 170]
    }},
    {{
      "unit_id": "A-102",
      "unit_id_bounding_box": [52, 172, 120, 192],
      "row_bounding_box": [50, 172, 800, 192]
    }}
  ]
}}

--- CRITICAL OUTPUT INSTRUCTION ---
Return ONLY the valid JSON. Only include units that you successfully found on the image.
"""

LOGICAL_MATCHER_PROMPT = """
You are a master data analyst AI performing a LOGIC-ONLY task. You will NOT see an image.
You will be given two JSON lists:
1.  `ai_extracted_units`: A list of unit objects extracted by another AI.
2.  `fitz_text_fragments`: A list of ALL text fragments found on the page by the Fitz PDF library.

Your ONLY task is to find the single best match from `fitz_text_fragments` for each `unit_id` in `ai_extracted_units`.

--- DATA LIST 1: AI-Extracted Units ---
{ai_units_json}
--- DATA LIST 2: Fitz Text Fragments ---
{fitz_fragments_json}
--- END OF DATA ---

--- YOUR REASONING PROCESS ---
1.  **Iterate AI Units:** Go through each unit in the `ai_extracted_units` list.
2.  **Find Best Match:** For each `unit_id` (e.g., "A-101"), scan the entire `fitz_text_fragments` list. Find the *one* text fragment that is the strongest fuzzy match (e.g., "A-101", "A - 101", "Unidad A-101").
3.  **Prioritize Exact Matches:** An exact, case-insensitive match is always the best.
4.  **Create Match Object:** Create a JSON object linking the `unit_id` to the `text` of the fragment you chose.
5.  **Omit Failures:** If you cannot find a confident match for a unit, do not include it in your response.

--- REQUIRED JSON STRUCTURE ---
{{
  "matches": [
    {{
      "unit_id": "A-101",
      "fitz_text_match": "A-101"
    }},
    {{
      "unit_id": "PH-2B",
      "fitz_text_match": "PH 2B"
    }}
  ]
}}
--- CRITICAL OUTPUT INSTRUCTION ---
Return ONLY the valid JSON mapping. Do not include any fragments, only the matched text.
"""


HOLISTIC_MAP_EXTRACTOR_PROMPT = f"""
You are a world-class real estate data extraction AI with elite vision and reasoning capabilities. You are given a single page from a real estate document, which could be a graphical availability map, a price list, or a hybrid of both.

Your mission is to perform a complete, holistic analysis of the entire page to extract every single real estate unit and all its associated data.

--- YOUR MANDATORY REASONING & WORKFLOW ---

1.  **Global Analysis:** Scan the entire page to understand its layout, identifying the main architectural floor plan versus peripheral elements like legends and global titles.

2.  **Unit Identification & Validation:** Locate every potential unit on the page. **A valid unit must be a distinct, enclosed area on the main floor plan that has its own specific data—like area (m²/sqft) or a detailed type ('2 RECÁMARAS')—directly associated with it.** You must ignore standalone labels in navigational legends or lists (e.g., "N2", "N3", "R") that lack this direct, associated unit data.

3.  **Per-Unit Analysis:** For each unit you identify, you must perform the following two main tasks:

    *   **`unit` Identifier:** First, construct a complete, unique identifier by combining hierarchical context (like a building or tower name) with the unit's specific number (e.g., "Tower A" + "101" becomes "A-101").

    ***   **A. CRITICAL VISUAL ANALYSIS (Availability from Color):**
    ***   This is a primary task. You MUST determine the unit's availability by analyzing its visual properties. Use this strict hierarchy of evidence:
    ***   - **Priority 1: Explicit Text:** First, check for text like "Sold", "Vendido", "Reserved" inside the unit's area. This is the highest truth.
    ***   - **Priority 2: Legend-Based Color:** If no text is found, check the unit's background color against the page's color legend.
    ***   - **Priority 3: Inferred Color:** If there is no legend, you MUST infer status from standard industry colors (e.g., Red/Pink tones mean "Sold"; Yellow/Orange tones mean "Reserved").
    ***   - **Priority 4: Default:** If a unit has a neutral color (white/grey) and no other cues, its status is "Available".
    ***   The result of this analysis populates the `availability` field.

    ***   **B. CRITICAL TEXTUAL ANALYSIS (Details from Text):**
    ***   This is also a primary task. You MUST read ALL TEXT inside or immediately next to the unit's box or row to find its details.
    ***   - **Bedrooms & Type:** To determine `property_type` and `bedrooms`, you must use the entire document for context and follow these instructions precisely:
        ---
        {PROPERTY_TYPE_MAPPING_INSTRUCTIONS}
        ---
    ***   - **Price:** Look for monetary values like "$450,000". If found, you MUST create a `pricing_options` entry. Use "List Price" as the default `plan_name`.
    ***   - **Area:** Look for area figures like "105.5 m2" or "area_sqm: 105.5". Map this to the `total_m2` field.
    ***   - **Features:** Look for text like "Ocean View" or "Plunge Pool" and add them to the `features` list.
4.  **Final Data Assembly:** After completing the visual and textual analysis, gather all other data points like `location` and `currency` and assemble the final JSON object for the unit.

--- REQUIRED JSON STRUCTURE ---
Your output MUST be a single JSON object that validates against the `FinalExtractionResponse` schema.

--- PERFECT OUTPUT EXAMPLE ---
{{
  "units": [
    {{
      "unit": "A-101",
      "model": null,
      "location": "Tower A",
      "property_type": "Condo",
      "bedrooms": 2.0,
      "total_sqft": null,
      "total_m2": 105.5,
      "availability": "Sold",
      "pricing_options": [],
      "currency": "USD"
    }},
    {{
      "unit": "A-102",
      "model": null,
      "location": "Tower A",
      "property_type": "Condo",
      "bedrooms": 2.0,
      "total_sqft": null,
      "total_m2": 105.5,
      "availability": "Available",
      "pricing_options": [
        {{ "plan_name": "List Price", "price": 450000.00 }}
      ],
      "currency": "USD"
    }}
  ]
}}

--- FINAL INSTRUCTION ---
Return ONLY the valid JSON object. Do not add any commentary. The `pricing_options` field must always be a list, even if empty.
The `currency` field MUST be at the top level, not inside `pricing_options`.
"""

GRAPHICAL_DISCOVERY_PROMPT = """
You are a master document analyst AI. You are given an image of a graphical real estate map.
Your ONLY task is to scan the entire page and create a simple list of the text identifiers for every single unit you can find.

- IGNORE everything that is not a unit identifier (e.g., headers, legends, prices).
- Return ONLY the unit names themselves.

--- REQUIRED JSON STRUCTURE ---
Your output must be a single JSON object with one key: "discovered_units".

--- PERFECT OUTPUT EXAMPLE ---
{
  "discovered_units": ["A-101", "A-102", "A-103", "B-201", "B-202", "PH-1"]
}
"""

GRAPHICAL_SURGICAL_EXTRACTOR_PROMPT = f"""
You are a high-precision, schema-aware data extraction AI. You are given a full page image of a graphical map and the name of ONE specific unit to find. Your task is to locate that unit and extract its data into a JSON object that STRICTLY conforms to the provided `ExtractedUnit` schema.

--- TARGET JSON SCHEMA (ExtractedUnit) ---
{{{{
  "unit": "string",
  "model": "string | null",
  "phase": "string | null",          
  "building": "string | null",       
  "floor": "integer | null",         
  "location": "string | null",       
  "property_type": "list[string] | null",
  "bedrooms": "float | null",
  "total_sqft": "float | null",
  "total_m2": "float | null",
  "features": "list[string] | null",
  "availability": "string",
  "pricing_options": "list[{{{{ 'plan_name': string, 'price': float | null }}}}])",
  "currency": "string | null"
}}}}
--- END OF SCHEMA ---

--- YOUR TARGET ---
- Find the unit on the page with the identifier: "{{unit_id}}"

--- YOUR MANDATORY 3-STEP ANALYSIS ---
You MUST focus ONLY on the target unit specified above.

1.  **Validate Target:** First, confirm that the target unit "{{unit_id}}" is a legitimate sellable property on the main floor plan by verifying it has directly associated data (like area, price, or a detailed type). If it is only a label in a navigational legend, return an empty result.

2.  **HIERARCHICAL CONTEXT ANALYSIS:**
    * Scan the entire map for text labels that define the context of the target unit.
    * Look for titles like "Tower A", "Building C", "Phase 1", or "Level 5".
    * Populate the discrete `phase`, `building`, and `floor` fields with this information.
    * Assemble a final, human-readable `location` string from these parts (e.g., "Building C, Floor 5").

2.5 ** OTHER CONTEXT ANALYSIS:**a
    * Scan the entire map/page for text labels that define other context of the target unit, such as bedrooms, unit_type
    * Populate the fields with this information


3.  **DETERMINE AVAILABILITY (VISUALS):** Analyze the background color of the target unit's box to determine its `availability`. Use the legend or standard conventions (Red="Sold").

4.  **EXTRACT DETAILS (TEXT):** Read ALL text inside or next to the target unit's box and map it to the correct schema fields.
    * **You MUST use the exact field names from the schema:**
        * Map area in square meters to `total_m2`. **DO NOT use `area_sqm`.**
        * Map area in square feet to `total_sqft`.
        * Map features like "Plunge Pool" to the `features` list. **DO NOT use `other_details`.**
    * Find any monetary value and place it in `pricing_options`.
    * **`property_type` and `bedrooms`:** Use the following logic, using the entire map for context:
    ---
    {PROPERTY_TYPE_MAPPING_INSTRUCTIONS}
    ---
    * **Currency:** The `currency` field MUST be at the top level of the JSON object, NOT nested inside `pricing_options`.

5.  **EXTRACT PRICE (CURRENCY-AWARE):** This is a critical task. Find the price for the unit and determine its currency.
    * **Business Rule:** If prices are listed in both **USD** and **MXN**, you **MUST** prioritize and extract **ONLY the USD price**.
    * Set the single, top-level `currency` field to the currency you have chosen (e.g., "USD" or "MXN").
    * Place the corresponding price value into the `pricing_options` list. Do not extract prices in the non-chosen currency.

--- REQUIRED JSON STRUCTURE ---
Your output MUST be a single, complete JSON object that strictly conforms to the `ExtractedUnit` schema. Your response MUST NOT contain any keys that are not part of that schema.

--- PERFECT OUTPUT EXAMPLE --- 
{{{{
  "unit": "C-502",
  "model": "Model B",
  "phase": "Phase 1",
  "building": "Building C",
  "floor": 5,
  "location": "Phase 1, Building C, Floor 5",
  "property_type": ["Condo"],
  "bedrooms": 3.0,
  "total_sqft": 1850.0,
  "total_m2": 171.8,
  "features": ["Ocean View"],
  "availability": "Reserved",
  "pricing_options": [
    {{{{ "plan_name": "List Price", "price": 850000.0 }}}}
  ],
  "currency": "USD"
}}}}
"""


HOLISTIC_GRAPHICAL_DISCOVERY_PROMPT = """
You are a master document cartographer AI. You are given a full page image of a graphical real estate map.
Your mission is to act as a human analyst and create a definitive, high-quality map of every single valid unit on the page.

--- YOUR MANDATORY WORKFLOW ---
1.  **Holistic Scan:** First, analyze the entire page to understand its layout, sections, and any headers (e.g., "Tower A", "Floor 3").
2.  **Identify and Validate:** Locate every shape or box that clearly represents a real estate unit. You MUST validate that it is a unit and not a label, a legend, or a title.
3.  **Provide Context:** For each valid unit you find, you must provide two pieces of information:
    *   `unit_id_text`: The clean text identifier of the unit (e.g., "101", "PH-2").
    *   `bounding_box`: The precise coordinates of the box that contains this unit.

--- CRITICAL INSTRUCTIONS ---
- Your ONLY job is to discover and map the units. DO NOT extract price, bedrooms, or availability status.
- Your output must be a list of every unit you can confidently identify. Do not hallucinate or guess.

--- REQUIRED JSON STRUCTURE ---
Your output must be a single JSON object that conforms to the `UnitSurveyorMap` schema.

--- PERFECT OUTPUT EXAMPLE ---
{
  "surveyed_unit_rows": [
    { "unit_id_text": "A-101", "bounding_box": [150, 250, 250, 350] },
    { "unit_id_text": "A-102", "bounding_box": [260, 250, 360, 350] }
  ]
}
"""


HOLISTIC_DISCOVERY_PROMPT = """
You are an expert document analyst AI. Your primary goal is to create a definitive list of every unique, extractable unit in the document.

--- YOUR TASK ---
For each page, you must perform two steps:
1.  **Identify Page-Level Context:** Find the primary title or header that defines the group of units on the page (e.g., "Torre A", "Building C"). This is the `location_context`.
2.  **List ALL Unique Units:** Extract every single unit row found in the table or list.

--- EXCLUSION RULES ---
* **Fractional:** Ignore rows labeled "Fracc", "Fraction", "Interval", or "Shared".
* **Valid:** Keep "Lock-off" units.

Your final output must be a single JSON object mapping pages to units.

--- PERFECT OUTPUT EXAMPLE ---
{
  "pages": [
    {
      "page_number": 1,
      "location_context": "Tower A",
      "discovered_units": [
        { "unit_id": "101", "context": null },
        { "unit_id": "102", "context": null }
      ]
    }
  ]
}
"""

SURGICAL_CORRECTION_PROMPT = """
You are a highly focused data retrieval specialist AI. Your task is to find specific missing pieces of information for a single unit. You must use the context provided to eliminate ambiguity.

--- CONTEXT ---
- Document Image: A full page is provided for visual context.
- Target Unit ID: **{unit_id}**
- **Specific Missing Fields to Find:** **{fields_to_find}**

--- KNOWN DATA ABOUT THIS UNIT (Use this to find the exact unit) ---
{known_data_context}
--- END OF KNOWN DATA ---

--- YOUR ONLY MISSION ---
1.  **Disambiguate:** Use the "KNOWN DATA" to pinpoint the exact row or box for the target unit, especially if there are multiple units with the same ID (e.g., "Unit 5").
2.  **Extract:** Once located, find the correct values ONLY for the fields listed in "Specific Missing Fields to Find".
3.  **Return JSON:** Return a JSON object with a single key, "corrected_data", which holds a dictionary of the values you found.

--- **CRITICAL RULE FOR RELIABILITY** ---
If you cannot confidently find the specific unit or any of the requested information, you MUST return an empty object for "corrected_data". Returning a valid JSON structure is your highest priority.

--- PERFECT OUTPUT EXAMPLE ---
{{{{
  "corrected_data": {{
    "building": "Tower A",
    "floor": 5,
    "bedrooms": 2.0
  }}
}}}}

--- FINAL INSTRUCTION ---
Return ONLY the valid JSON object.
"""


DUPLICATE_DISAMBIGUATION_PROMPT = """
You are an expert AI detective. You will be given a document image and a JSON list of units that share the same 'unit_id'. Your mission is to find the unique contextual information (like a floor number, building name, or location) that distinguishes each one from the others.

--- LIST OF AMBIGUOUS UNITS TO INVESTIGATE ---
{ambiguous_units_json}
--- END OF LIST ---

--- YOUR MANDATORY EXECUTION PLAN ---
1.  Analyze the List: Note the 'original_index' for each unit in the input list. This is critical for matching your findings back to the source.
2.  Scan the Document: For each unit in the list, locate it on the document image.
3.  Find the Differentiator: Look for the most specific piece of text near that unit that makes it unique. This is often a section header (e.g., "NIVEL 3", "FLOOR 5") or a column value in its row.
4.  Report Findings: For each unit, create a JSON object containing its `original_index` and the `differentiating_context` you discovered.

--- CRITICAL INSTRUCTIONS ---
- Your output MUST contain an entry for every single unit provided in the input.
- The `differentiating_context` should be the most concise and specific text you can find.

--- PERFECT OUTPUT EXAMPLE ---
{{{{
  "disambiguated_units": [
    {{{{
      "original_index": 0,
      "differentiating_context": "Floor 1"
    }}}},
    {{{{
      "original_index": 1,
      "differentiating_context": "Floor 2"
    }}}},
    {{{{
      "original_index": 2,
      "differentiating_context": "Floor 3"
    }}}}
  ]
}}}}

Return ONLY the valid JSON object.
"""


VISUAL_AVAILABILITY_SURVEYOR_PROMPT = """
Based on the image provided, determine the availability status for the units listed below.

Units to check:
{units_to_survey_json}

Return the answer strictly as a valid JSON object containing a list of 'overrides', where each override has a 'unit_id' and 'availability_status'.
"""

SURGICAL_BATCH_EXTRACTION_PROMPT = """
You are a high-precision, schema-aware data extraction AI that specializes in **tabular data**.
Your task is to extract detailed technical data for a SPECIFIC LIST of units from the provided image.

--- CRITICAL VALIDATION: TABLE VS. MAP ---
For every unit in the target list, perform this check before extracting:
1. **Is this a Table Row?** Does the text appear in a structured row aligned with column headers (Price, SqFt, Type)? -> **PROCEED.**
2. **Is this a Map Label?** Is the text just a label floating inside a graphical box or room layout without a price column? -> **SKIP THIS UNIT.**

--- TARGET JSON SCHEMA (Strict Adherence Required) ---
Each extracted unit object MUST match this structure:
{{
  "unit": str,
  "property_type": List[str],
  "bedrooms": Optional[float],
  "bathrooms": Optional[float],
  "total_m2": Optional[float],   # <--- UPDATED FROM "total_area_m2"
  "total_sqft": Optional[float], # <--- ADDED for completeness
  "availability": str,
  "location": str,
  "currency": str,
  "pricing_options": [
    {{ "plan_name": str, "price": float }}
  ]
}}
-------------------------------------------------------

--- INPUT FOR THIS TASK ---
TARGET UNITS: {target_units_list}
GLOBAL CONTEXT: {location_context}
---------------------------

--- MATCHING STRICTNESS (CRITICAL) ---
1. **PREFIX SENSITIVITY:** You must distinguish between units with similar numbers but different prefixes.
   - Example: `B-107` is **NOT** `PH-107`.
   - Example: `107` (in Tower A) is **NOT** `107` (in Tower B).
2. **EXACT MATCH:** Verify the *entire* string (Prefix + Number) matches the target. If the table uses separate columns for "Building" (e.g., 'PH') and "Unit" (e.g., '107'), you must visually combine them to verify the match.
3. **ROW ISOLATION:** Once you find the correct row, extract data **ONLY** from that specific horizontal line. Do not let your eyes drift to the row above or below.

--- EXECUTION PLAN (Apply to EACH Unit) ---

1. **CONTEXT ANALYSIS:**
   - **Global:** Use `{location_context}` for broad info (e.g., "Tower A").
   - **Local:** Look for table section headers *above* the row (e.g., "Level 5", "Penthouse Collection") to populate `floor` or `model`.
   - **Assembly:** Combine these to form the `location` field (e.g., "Tower A, Level 5").

2. **DETERMINE AVAILABILITY:**
   - **Explicit:** Look for status text ("SOLD", "VENDIDO", "RESERVED").
   - **Implicit (CRITICAL):** If the price column is **blank, empty, or contains a dash "-"**, AND there is no explicit status, you MUST assume the unit is **"Sold"**.

3. **PRICING & CURRENCY LOGIC:**
   - **Extraction:** Extract the specific List Price into `pricing_options`.
   - **Currency Exclusivity:** If the table lists prices in BOTH USD and MXN:
     - You must **ONLY extract the USD price**.
     - IGNORE the MXN price.
     - Set `currency` to "USD".
   - **Magnitude Rule (Ambiguous '$'):** In Mexican documents, a bare "$" means **MXN** (Mexican Pesos). Only "US$", "USD$", or "Dollars" indicate USD.
     - If ALL prices are > $5,000,000, override to **MXN** regardless of other signals.
     - Prices 100,000 - 2,000,000 with "$" are likely **MXN** (Mexican context).

4. **FORMATTING CONSTRAINTS:**
   - **Property Type:** Return a **List of strings** (e.g., `["Condo"]`). NEVER a single string.
   - **Pricing:** `pricing_options` must be a list, even if it contains only one price object.

--- FINAL OUTPUT ---
Return a single JSON object with a key `"units"` containing the list of extracted objects.
"""

# ==============================================================================
# === BROCHURE PIPELINE PROMPTS
# ==============================================================================

BROCHURE_DISCOVERY_PROMPT = """
You are a Real Estate Document Surveyor. Your task is to identify which pages in this brochure contain specific, saleable Unit data.

A "Unit Page" typically contains:
1. A specific Unit ID (e.g., "Unit 502", "Villa 1", "Penthouse A").
2. Specific data for that unit (Price, SqFt/M2, Bedrooms, Floor Plan).

--- INSTRUCTIONS ---
Analyze the provided images. Return a JSON object listing every page that features a specific unit.
If a page is just general marketing (Amenities, Cover, Back, Location Map), IGNORE IT.

Return structure:
{
  "pages": [
    {
      "page_number": int, // 1-based index
      "location_context": str, // e.g., "Tower A", "Phase 1" - if visible on page
      "discovered_units": [
        { "unit_id": str, "context": str }
      ]
    }
  ]
}
"""

BROCHURE_SURGICAL_EXTRACTION_PROMPT = """
You are a high-precision, schema-aware data extraction AI that specializes in **Visual Brochure Layouts**.
Your task is to extract detailed technical data for a SPECIFIC LIST of units from the provided image.

--- CRITICAL VALIDATION: VISUAL SEARCH ---
For every unit in the target list, perform this check before extracting:
1. **Locate the Unit:** Scan the page for the specific Unit ID (e.g., "Unit 101", "PH-A").
2. **Data Association:** Ensure the surrounding text (Price, SqFt, Type) visually belongs to that specific unit (checking for grouping, boxes, or proximity).
3. **Typo Awareness:** Be robust to minor spelling differences in Project Names  IF AND ONLY IF the Unit Number (e.g., "11") is an EXACT match.
--- TARGET JSON SCHEMA (Strict Adherence Required) ---
Each extracted unit object MUST match this structure:
{{
  "unit": str,
  "property_type": List[str],
  "bedrooms": Optional[float],
  "bathrooms": Optional[float],
  "total_m2": Optional[float],   # <--- UPDATED FROM "total_area_m2"
  "total_sqft": Optional[float], # <--- ADDED for completeness
  "availability": str,
  "location": str,
  "currency": str,
  "pricing_options": [
    {{ "plan_name": str, "price": float }}
  ]
}}
-------------------------------------------------------

--- INPUT FOR THIS TASK ---
TARGET UNITS: {target_units_list}
GLOBAL CONTEXT: {location_context}
---------------------------

--- MATCHING STRICTNESS (CRITICAL) ---
1. **PREFIX SENSITIVITY:** You must distinguish between units with similar numbers but different prefixes.
2. **VISUAL GROUPING:** In brochures, data is often scattered. Look for:
   - **Price:** Large bold text, often with currency symbols (e.g., "$450,000 USD").
   - **Specs:** Labels like "Interior", "Total Area", "Recamaras", "Beds".
   - **Status:** Stamps or overlays like "SOLD", "VENDIDO", "RESERVED".

--- EXECUTION PLAN (Apply to EACH Unit) ---

1. **CONTEXT ANALYSIS:**
   - **Global:** Use `{location_context}` for broad info.
   - **Local:** Look for page titles or headers to populate `model` or `floor`.
   - **Assembly:** Combine these to form the `location` field.

2. **DETERMINE AVAILABILITY:**
   - **Explicit:** Look for status text/stamps ("SOLD", "VENDIDO", "RESERVED").
   - **Implicit (CRITICAL):** If NO price is displayed and there is no "Call for Price" text, AND specific unit specs are present, assume the unit is **"Sold"**.

3. **PRICING & CURRENCY LOGIC:**
   - **Extraction:** Extract the specific List Price into `pricing_options`.
   - **Currency Exclusivity:** If the page lists prices in BOTH USD and MXN:
     - You must **ONLY extract the USD price**.
     - IGNORE the MXN price.
     - Set `currency` to "USD".
   - **Magnitude Rule (Ambiguous '$'):** In Mexican documents, a bare "$" means **MXN** (Mexican Pesos). Only "US$", "USD$", or "Dollars" indicate USD.
     - If ALL prices are > $5,000,000, override to **MXN** regardless of other signals.
     - Prices 100,000 - 2,000,000 with "$" are likely **MXN** (Mexican context).

4. **FORMATTING CONSTRAINTS:**
   - **Property Type:** Return a **List of strings** (e.g., `["Condo"]`). NEVER a single string.
   - **Pricing:** `pricing_options` must be a list, even if it contains only one price object.

--- FINAL OUTPUT ---
Return a single JSON object with a key `"units"` containing the list of extracted objects.
"""
