# filename: shared_models_v92.py

from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
from enum import Enum

# ==============================================================================
# === SECTION 1: FINAL & CLASSIFICATION SCHEMAS
# ==============================================================================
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
    property_type: Optional[str] = None
    bedrooms: Optional[float] = None
    total_sqft: Optional[float] = None
    total_m2: Optional[float] = None
    availability: str = "Available"
    pricing_options: List[PricingOption] = Field(default_factory=list)
    currency: Optional[str] = None

class FinalExtractionResponse(BaseModel):
    units: List[ExtractedUnit]

# ==============================================================================
# === SECTION 2: TABULAR PIPELINE MODELS (THE INFORMED PIPELINE)
# ==============================================================================
class GridCell(BaseModel):
    cell_id: str
    bounding_box: List[int]

class GridMap(BaseModel):
    grid_cells: List[GridCell]

class CellType(str, Enum):
    VERTICAL_HEADER_ZONE = "Vertical Header Zone"
    COLUMN_HEADER = "Column Header"
    DATA_ZONE = "Data Zone"
    OTHER = "Other"

class TaggedGridCell(GridCell):
    cell_type: CellType
    inferred_context: Optional[Dict[str, Any]] = None

class TaggedGrid(BaseModel):
    tagged_cells: List[TaggedGridCell]

class SurveyedUnitRow(BaseModel):
    unit_id_text: str
    bounding_box: List[int]

class UnitSurveyorMap(BaseModel):
    surveyed_unit_rows: List[SurveyedUnitRow]

# ==============================================================================
# === SECTION 3: GRAPHICAL & BROCHURE PIPELINE MODELS
# ==============================================================================
class SurveyedHeader(BaseModel):
    header_text: str
    bounding_box: List[int]
    inferred_context: Dict[str, Any]

class HeaderSurveyorMap(BaseModel):
    surveyed_headers: List[SurveyedHeader]

class UnitGroup(BaseModel):
    canonical_name: str
    member_units: List[str]

class UnitGroupingResponse(BaseModel):
    unit_groups: List[UnitGroup]

# ==============================================================================
# === SECTION 4: UNIVERSAL ENRICHMENT SCHEMA
# ==============================================================================
class EnrichedUnit(BaseModel):
    unit_id_text: str
    bounding_box: List[int]
    structural_context: Dict[str, Any]
    visual_context: Optional[Dict[str, Any]] = None

class EnrichedMap(BaseModel):
    enriched_units: List[EnrichedUnit]
