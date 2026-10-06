#!/usr/bin/env python3
"""
Headless OAuth 2.0 Drive API Test

Run this on the SERVER after you have placed token.json in /REAIupdate/.
It will use the refresh token to silently authenticate and list a public folder.

Usage:
  python scripts/drive_oauth_test.py <folder_id>
  
Example:
  python scripts/drive_oauth_test.py 1Tkm5MVlgBcR__d3TOa3UMu5MeNoIE6nj
"""
import os
import sys
import json

SCOPES = ['https://www.googleapis.com/auth/drive.readonly']
TOKEN_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'token.json')


def main():
    if len(sys.argv) < 2:
        folder_id = '1Tkm5MVlgBcR__d3TOa3UMu5MeNoIE6nj'  # Zonna root folder as default
        print(f"No folder ID provided. Using default: {folder_id}")
    else:
        folder_id = sys.argv[1]

    if not os.path.exists(TOKEN_FILE):
        print(f"ERROR: {TOKEN_FILE} not found.")
        print("Run scripts/generate_drive_token.py on your local machine first,")
        print("then copy the resulting token.json to the server.")
        sys.exit(1)

    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print("Token expired. Refreshing...")
            creds.refresh(Request())
            with open(TOKEN_FILE, 'w') as f:
                f.write(creds.to_json())
            print("Token refreshed and saved.")
        else:
            print("ERROR: token.json is invalid. Run generate_drive_token.py again.")
            sys.exit(1)

    service = build('drive', 'v3', credentials=creds)

    print(f"Sweeping folder: {folder_id}")
    print("=" * 60)

    query = f"'{folder_id}' in parents and trashed=false"
    results = service.files().list(
        q=query,
        spaces='drive',
        fields="nextPageToken, files(id, name, mimeType, size)",
        includeItemsFromAllDrives=True,
        supportsAllDrives=True,
        pageSize=100
    ).execute()

    items = results.get('files', [])

    if not items:
        print("No files found in this folder.")
        print("The folder may not be accessible with this Google account.")
    else:
        print(f"Found {len(items)} files/folders:")
        for item in items:
            mime = item.get('mimeType', '?')
            size = item.get('size', '')
            size_str = f" ({int(size) // 1024}KB)" if size else ""
            print(f"  {item['name']} [{mime}]{size_str}")

    print("=" * 60)
    print("OAuth 2.0 Drive access is working!")


if __name__ == '__main__':
    main()
