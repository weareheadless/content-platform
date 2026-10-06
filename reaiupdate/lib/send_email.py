# -*- coding: utf-8 -*-
# Filename: send_email.py
# Description: A standalone script to send emails using Brevo.
# It reads credentials from environment variables and accepts a subject and message as command-line arguments.

import smtplib
import os
import argparse
import sys
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

def send_email(subject: str, message: str):
    """
    Connects to Brevo's SMTP server and sends an email.
    """
    # --- 1. Get Configuration from Environment Variables ---
    sender_email = os.getenv("BREVO_SENDER_EMAIL")
    smtp_user = os.getenv("BREVO_SMTP_USER")
    smtp_pass = os.getenv("BREVO_SMTP_PASS")
    recipient_email = os.getenv("RECIPIENT_EMAIL")

    if not all([smtp_user, smtp_pass, recipient_email]):
        print("Error: Please set BREVO_SMTP_USER, BREVO_SMTP_PASS, and RECIPIENT_EMAIL environment variables.", file=sys.stderr)
        sys.exit(1)

    # --- 2. Construct the Email Message ---
    msg = MIMEMultipart()
    msg['From'] = sender_email
    msg['To'] = recipient_email
    msg['Subject'] = subject
    msg.attach(MIMEText(message, 'plain', 'utf-8'))

    # --- 3. Connect to Server and Send ---
    try:
        # Using port 587 with STARTTLS is the recommended approach.
        with smtplib.SMTP("smtp-relay.brevo.com", 587) as server:
            server.starttls()  # Secure the connection
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
            print("Email sent successfully!")
    except Exception as e:
        print(f"Failed to send email: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    # --- 4. Set up Command-Line Argument Parsing ---
    parser = argparse.ArgumentParser(description="Send an email notification via Brevo.")
    parser.add_argument("subject", type=str, help="The subject line of the email.")
    parser.add_argument("message", type=str, help="The body content of the email.")
    
    args = parser.parse_args()

    # --- 5. Call the Main Function ---
    send_email(args.subject, args.message)
