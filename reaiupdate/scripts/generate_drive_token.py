#!/usr/bin/env python3
"""
One-Time Local Login Script for Google Drive OAuth 2.0

Run this ONCE on your personal computer (with a browser).
It will open a browser window — log in with the Google account
that has access to the real estate Drive folders.

Prerequisites:
  1. Go to https://console.cloud.google.com/apis/credentials
  2. Create Credentials > OAuth client ID > "Desktop app"
  3. Download the resulting credentials.json
  4. Place credentials.json in the same directory as this script

What this does:
  - Requests offline access (access_type='offline') to get a refresh token
  - Saves the refresh token to token.json
  - You then move token.json to the server alongside the automation code

Usage:
  python scripts/generate_drive_token.py
"""
import os
import sys
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ['https://www.googleapis.com/auth/drive.readonly']
CREDENTIALS_FILE = 'credentials.json'
TOKEN_FILE = 'token.json'


def generate_refresh_token():
    if not os.path.exists(CREDENTIALS_FILE):
        print(f"ERROR: {CREDENTIALS_FILE} not found.")
        print("Download your OAuth 2.0 Client ID credentials from")
        print("https://console.cloud.google.com/apis/credentials")
        print("and save them as 'credentials.json' in this directory.")
        sys.exit(1)

    flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, scopes=SCOPES)

    # access_type='offline' is the magic parameter that requests a refresh token.
    # prompt='consent' forces Google to issue a new refresh token even if you've logged in before.
    creds = flow.run_local_server(port=0, access_type='offline', prompt='consent')

    with open(TOKEN_FILE, 'w') as token_file:
        token_file.write(creds.to_json())

    print(f"\nSuccess! {TOKEN_FILE} has been created.")
    print(f"Move this file to the server at: /REAIupdate/{TOKEN_FILE}")
    print("The automation code will use it automatically.")


if __name__ == '__main__':
    generate_refresh_token()
