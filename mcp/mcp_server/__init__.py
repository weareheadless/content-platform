# -*- coding: utf-8 -*-
"""
Casamigo MCP Catalog — package root.

Modules:
  config      — central configuration
  db          — SQLite catalog (developments, documents, leads, crawl_state)
  drive       — Google Drive auth + listing + download
  classifier  — document classification (10-type taxonomy + other)
  extractor   — text extraction (fitz + Zerox OCR fallback)
  compressor  — PDF compression (Ghostscript)
  seeds       — BaseTotal + dev_data seed ingestion
  links       — signed public URLs for documents
  leads       — lead capture + email notification
  catalog     — resolver: development + documents lookup for the MCP server
"""
from . import config  # noqa: F401

__version__ = "0.1.0"