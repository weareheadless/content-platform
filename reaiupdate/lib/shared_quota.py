# -*- coding: utf-8 -*-
# Filename: shared_quota.py
# Description: A persistent, file-based quota manager for sharing API call limits
# across multiple scripts/daemon instances.

import os
import json
import logging
from datetime import datetime, timedelta
import fcntl # For file locking on Unix-based systems (like a VPS)
import time # For buffer sleep

class BaseQuotaManager:
    """
    A file-backed, process-safe class to manage a daily API call quota.
    It reads from and writes to a shared JSON file to persist its state,
    and uses file locking to prevent race conditions.
    """
    def __init__(self, daily_limit: int, state_file_path: str):
        """
        Initializes the quota manager.

        Args:
            daily_limit (int): The maximum number of calls/pages allowed per 24-hour period.
            state_file_path (str): The path to the JSON file for storing state.
        """
        self.daily_limit = daily_limit
        self.state_file = state_file_path
        self.current_count = 0
        self.quota_period_start = datetime.now() # Initialize to current time, will be loaded/updated
        
        # Ensure the directory for the state file exists
        os.makedirs(os.path.dirname(state_file_path) or '.', exist_ok=True)
        
        self._load_state() # Load initial state

    def _load_state(self):
        """
        Loads state from the file, applying a file lock.
        Resets the counter if a new 24-hour period has started.
        """
        try:
            # Use 'a+' mode to create the file if it doesn't exist, and allow read/write
            with open(self.state_file, 'a+') as f:
                fcntl.flock(f, fcntl.LOCK_EX) # Acquire an exclusive lock

                f.seek(0) # Move cursor to the beginning to read
                content = f.read()

                if content:
                    state = json.loads(content)
                    self.current_count = int(state.get('current_count', 0))
                    self.quota_period_start = datetime.fromisoformat(state.get('quota_period_start'))
                else:
                    # File is empty/new, initialize state and save it
                    self.current_count = 0
                    self.quota_period_start = datetime.now()
                    self._save_state_nolock(f)
                
                # Check if we need to reset the quota (24-hour rolling window)
                if datetime.now() >= self.quota_period_start + timedelta(days=1):
                    logging.info(f"24-hour period for {self.__class__.__name__} has passed. Resetting quota.")
                    self.current_count = 0
                    self.quota_period_start = datetime.now()
                    self._save_state_nolock(f) # Save the reset state
                
                fcntl.flock(f, fcntl.LOCK_UN) # Release the lock
        except (IOError, json.JSONDecodeError, ValueError) as e:
            logging.error(f"Could not load or parse quota state file '{self.state_file}'. Resetting state. Error: {e}", exc_info=True)
            self._reset_and_save() # Force reset if loading fails

    def _save_state_nolock(self, file_handle):
        """
        Internal save method that assumes a file lock is already held by the caller.
        Writes the current state to the provided file handle.
        """
        state = {
            'current_count': self.current_count,
            'quota_period_start': self.quota_period_start.isoformat()
        }
        file_handle.seek(0)
        file_handle.truncate() # Clear existing content
        json.dump(state, file_handle)
        file_handle.flush() # Ensure data is written to disk

    def _reset_and_save(self):
        """Force resets the state to zero and saves it to the file."""
        self.current_count = 0
        self.quota_period_start = datetime.now()
        try:
            with open(self.state_file, 'w') as f: # Use 'w' to create/overwrite
                fcntl.flock(f, fcntl.LOCK_EX)
                self._save_state_nolock(f)
                fcntl.flock(f, fcntl.LOCK_UN)
        except IOError as e:
            logging.critical(f"CRITICAL: Could not write updated state to file '{self.state_file}': {e}")
            # If we can't save the state, the quota system is broken.
            # Depending on severity, you might want to sys.exit(1) here.

    def is_quota_exceeded(self) -> bool:
        """
        Checks if the daily quota has been reached. Always loads the latest state first.
        """
        self._load_state() # Always get the latest state before checking
        return self.current_count >= self.daily_limit

    def record_call(self, count: int = 1):
        """
        Increments the call counter by 'count' and saves the new state.
        Args:
            count (int): The number of calls/pages to record. Defaults to 1.
        """
        self._load_state() # Get latest state before incrementing
        self.current_count += count
        logging.info(f"API call recorded for {self.__class__.__name__}. Today's count: {self.current_count}/{self.daily_limit}")
        try:
            with open(self.state_file, 'w') as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                self._save_state_nolock(f)
                fcntl.flock(f, fcntl.LOCK_UN)
        except IOError as e:
            logging.critical(f"CRITICAL: Could not write updated state to file '{self.state_file}': {e}")

    def get_seconds_until_reset(self) -> float:
        """
        Calculates the time remaining until the quota resets.
        Always loads the latest state first.
        """
        self._load_state()
        # Calculate the exact time of the next reset
        next_reset_time = self.quota_period_start + timedelta(days=1)
        # Add a small buffer to avoid immediate re-exceedance issues right after reset
        # E.g., if reset is at 00:00:00, ensure we wait until 00:00:05 before proceeding.
        reset_buffer_seconds = 5
        
        time_left = next_reset_time - datetime.now()
        
        # Ensure we always return a positive duration, even if time has passed
        return max(0, time_left.total_seconds() + reset_buffer_seconds)

class GeminiVisionQuotaManager(BaseQuotaManager):
    """Legacy Google Vision compatibility shim.

    The active MCP pipeline no longer uses Google Vision. Keep the old API
    surface for retired callers, but do not create or read a persistent state
    file.
    """
    def __init__(self, daily_limit: int):
        self.daily_limit = daily_limit
        self.current_count = 0

    def is_quota_exceeded(self) -> bool:
        return self.current_count >= self.daily_limit

    def record_call(self, count: int = 1):
        self.current_count += count

    def get_seconds_until_reset(self) -> float:
        return 0.0

class DocumentAIQuotaManager(BaseQuotaManager):
    """Specific quota manager for Google Cloud Document AI API."""
    def __init__(self, daily_limit: int):
        super().__init__(daily_limit, '/tmp/document_ai_quota_state.json')
        logging.info(f"DocumentAIQuotaManager initialized. Daily limit: {self.daily_limit}. Current count: {self.current_count}. State file: '{self.state_file}'")
