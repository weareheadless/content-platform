# extraction_helper.py

import json
import logging
from typing import List, Dict, Any, Optional
from pydantic import BaseModel
import google.generativeai as genai
import io                  # <-- ADD THIS LINE
from PIL import Image      # <-- ADD THIS LINE

# Import the new prompt from the universal_extractor
from ingestion.universal_extractor import GUIDED_EXTRACTOR_PROMPT, FinalExtractionResponse, ExtractedUnit

class ExtractionResult(BaseModel):
    status: str  # "SUCCESS" or "FAILURE"
    data: Optional[FinalExtractionResponse] = None
    message: Optional[str] = None

def run_guided_extraction(image_bytes: bytes, template: Dict, gemini_model: genai.GenerativeModel) -> ExtractionResult:
    logging.info(f"Attempting guided extraction with template: '{template.get('template_name')}'")
    
    try:
        template_json_str = json.dumps(template, indent=2)
        prompt = GUIDED_EXTRACTOR_PROMPT.format(template_json=template_json_str)
        
        # This line will now work because 'Image' and 'io' are defined
        response = gemini_model.generate_content(
            [prompt, Image.open(io.BytesIO(image_bytes))],
            generation_config={"response_mime_type": "application/json"}
        )
        
        # Clean the response to ensure it's valid JSON
        # This handles cases where the model might add markdown backticks
        raw_text = response.text
        start_index = raw_text.find('{')
        end_index = raw_text.rfind('}')
        if start_index == -1 or end_index == -1:
            return ExtractionResult(status="FAILURE", message="AI response was not valid JSON.")
        
        clean_json_text = raw_text[start_index:end_index+1]
        response_data = json.loads(clean_json_text)
        
        # Validate the response from the AI
        if "confidence_scores" not in response_data or "extracted_data" not in response_data:
            return ExtractionResult(status="FAILURE", message="AI response did not contain required keys: 'confidence_scores' and 'extracted_data'.")

        scores = response_data["confidence_scores"]
        # Handle case where scores might be empty
        if not scores:
             # If there are no scores, but we have data, we can assume success with 100% confidence for now.
             # This handles documents that might only have a unit ID column and nothing else to map.
             avg_confidence = 1.0
        else:
             avg_confidence = sum(scores.values()) / len(scores)

        threshold = template.get("confidence_threshold", 0.85)

        if avg_confidence < threshold:
            return ExtractionResult(status="FAILURE", message=f"Average confidence ({avg_confidence:.2f}) was below threshold ({threshold}).")

        # Convert the raw dictionaries into the script's Pydantic models
        # This will raise an error if the 'extracted_data' doesn't match the model, which is good for debugging.
        units = [ExtractedUnit.model_validate(unit_data) for unit_data in response_data["extracted_data"]]
        final_extraction = FinalExtractionResponse(units=units)
        
        return ExtractionResult(status="SUCCESS", data=final_extraction)

    except Exception as e:
        logging.error(f"An error occurred during guided extraction: {e}", exc_info=True)
        return ExtractionResult(status="FAILURE", message=str(e))
