#!/usr/bin/env python3
"""
Test script for email_tools.py — run this directly, no AI involved.

Usage:
  python3 test_email.py read           # print your 5 most recent emails
  python3 test_email.py send you@x.com # send a test email to that address
"""

import sys
from email_tools import read_recent_emails, send_email


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 test_email.py [read | send <to_address>]")
        sys.exit(1)

    command = sys.argv[1]

    if command == "read":
        print("Fetching 5 most recent emails...\n")
        try:
            emails = read_recent_emails(n=5)
        except Exception as e:
            print(f"FAILED: {e}")
            sys.exit(1)

        if not emails:
            print("No emails found (mailbox empty, or wrong folder name).")
        for i, e in enumerate(emails, 1):
            print(f"{i}. From: {e['from']}")
            print(f"   Subject: {e['subject']}")
            print(f"   Date: {e['date']}\n")

    elif command == "send":
        if len(sys.argv) < 3:
            print("Usage: python3 test_email.py send <to_address>")
            sys.exit(1)
        to = sys.argv[2]
        print(f"Sending test email to {to}...")
        try:
            send_email(
                to=to,
                subject="Jarvis test email",
                body="This is a test send from Jarvis email_tools.py. If you got this, sending works.",
            )
        except Exception as e:
            print(f"FAILED: {e}")
            sys.exit(1)
        print("Sent. Check the inbox to confirm it actually arrived.")

    else:
        print(f"Unknown command: {command}")
        sys.exit(1)


if __name__ == "__main__":
    main()
