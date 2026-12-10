"""Provision the Apps Script fencing capability (B1).

Usage (Render shell or a trusted operator machine with DATABASE_URL):

    python scripts/provision_dr_capability.py            # generate a new capability
    python scripts/provision_dr_capability.py --rotate   # replace the old one

The capability is printed once, to stdout only. It is never logged, never
stored in a file and never written to a spreadsheet. PostgreSQL keeps only its
SHA-256 hash (public.dr_monitor.token_hash).

Copy the printed value into the master spreadsheet:
  Extensions -> Apps Script -> Project Settings -> Script properties
  DR_FENCE_CAPABILITY = <value>
"""
import argparse
import hashlib
import os
import secrets
import sys

import psycopg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rotate", action="store_true",
                        help="replace an existing capability (old one stops working)")
    args = parser.parse_args()
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL is not set")
    capability = secrets.token_urlsafe(48)
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            if not args.rotate:
                cur.execute("SELECT token_hash IS NOT NULL FROM public.dr_monitor WHERE singleton")
                row = cur.fetchone()
                if row and row[0]:
                    sys.exit("A capability already exists. Use --rotate to replace it.")
            cur.execute("SELECT public.dr_provision_capability(%s)", (capability,))
            # Compare in Python so this works without the pgcrypto extension.
            cur.execute("SELECT token_hash, encode(token_hash,'hex') FROM public.dr_monitor WHERE singleton")
            stored, hexed = cur.fetchone()
        conn.commit()
    expected = hashlib.sha256(capability.encode()).hexdigest()
    if hexed != expected:
        sys.exit("Provisioning verification failed")
    print("Capability provisioned. Store it now; it cannot be read again.\n")
    print(capability)
    print("\nApps Script script property: DR_FENCE_CAPABILITY")


if __name__ == "__main__":
    main()
