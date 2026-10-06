# processors/base.py

"""
Defines the abstract base class (interface) for all document processors.

This module provides the `Processor` class, which serves as the foundational
"contract" for any class that intends to process a document within the
Chain of Responsibility pattern. By inheriting from this ABC, concrete
processor implementations are forced to provide a consistent interface,
making the system scalable, predictable, and robust.
"""

import abc
from typing import Any, Dict, List


class Processor(abc.ABC):
    """
    An abstract base class that defines the interface for a document processor.

    Each concrete processor must implement two methods: `can_handle` and `process`.
    This structure separates the cheap, initial check from the expensive,
    full-processing logic, which is a core tenet of the Chain of
    Responsibility pattern.
    """

    @abc.abstractmethod
    def can_handle(self, pdf_bytes: bytes, file_name: str) -> bool:
        """
        Determines if this processor is suitable for handling the given document.

        This method should be a **fast, cheap, and deterministic** check. It's
        the first gate in the chain and is called on every processor for every
        document. Therefore, it must execute quickly to avoid bottlenecks.

        Good implementations typically rely on:
        - Regular expressions on extracted text.
        - Keyword searches for specific phrases.
        - Filename pattern matching.

        This method should **AVOID** expensive operations like:
        - Network requests.
        - Large model (LLM/AI) API calls.
        - Complex computations.

        Args:
            pdf_bytes: The raw byte content of the PDF file.
            file_name: The original name of the file.

        Returns:
            True if this processor can handle the document, False otherwise.
        """
        pass

    @abc.abstractmethod
    def process(
        self, pdf_bytes: bytes, source_path: str, **kwargs
    ) -> List[Dict[str, Any]]:
        """
        Performs the main data extraction and processing logic on the document.

        This is where the heavy lifting happens. This method is only called
        if `can_handle` returns True. Implementations will typically include
        all the business logic for parsing the document and extracting the
        required data fields.

        This is the appropriate place for **expensive operations**, such as:
        - Making API calls to AI/LLM services (e.g., GPT, Gemini).
        - Performing complex data transformations.
        - Interacting with databases or other external systems.

        Args:
            pdf_bytes: The raw byte content of the PDF file.
            source_path: The original file path or identifier for the document.
            **kwargs: Optional dictionary for additional parameters or context
                      that future implementations might need.

        Returns:
            A list of dictionaries, where each dictionary represents a
            structured data record extracted from the document.
        """
        pass
