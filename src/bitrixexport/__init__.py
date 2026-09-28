"""SDK for exporting Bitrix24 CRM data as JSON."""

import argparse
import json
import sys

from .auth import BitrixOAuth, TokenSet
from .client import BitrixClient
from .config import client_from_env, export_defaults, oauth_from_env
from .errors import BitrixAuthError, BitrixError
from .forms import find_form, list_forms
from .leads import build_lead_filter, export_leads

__all__ = [
    "BitrixAuthError",
    "BitrixClient",
    "BitrixError",
    "BitrixOAuth",
    "TokenSet",
    "build_lead_filter",
    "client_from_env",
    "export_leads",
    "find_form",
    "list_forms",
    "main",
]


def main() -> None:
    parser = argparse.ArgumentParser(prog="bitrixexport", description="Export Bitrix24 leads as JSON")
    parser.add_argument("--forms", action="store_true", help="List CRM web forms (id, name) and exit")
    parser.add_argument("--form-id", type=int, help="Web form id from --forms (exact match)")
    parser.add_argument("--form-name", help="Defaults to BITRIX_FORM_NAME")
    parser.add_argument("--date", help="Single day, YYYY-MM-DD")
    parser.add_argument("--date-from", help="Defaults to BITRIX_DATE_FROM")
    parser.add_argument("--date-to", help="Inclusive; defaults to BITRIX_DATE_TO")
    parser.add_argument("--date-field", choices=["createdTime", "updatedTime", "movedTime"], default="createdTime")
    parser.add_argument("--form-field", choices=["title", "sourceDescription", "sourceId"], default="title")
    parser.add_argument("--match", choices=["contains", "exact"], default="contains")
    parser.add_argument("--select", help="Comma-separated fields, or * for all")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--contact-details", action="store_true",
                        help="Add contact: {email, first_name, last_name, phone} to each lead")
    parser.add_argument("--token", action="store_true",
                        help="Only generate an access token (and save the rotated refresh token), then print it")
    args = parser.parse_args()
    # Windows defaults redirected stdout to the ANSI code page; JSON consumers expect UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")

    if args.token:
        try:
            auth = oauth_from_env()
            tokens = auth.get_tokens()
        except ValueError as e:
            parser.error(str(e))
        except BitrixError as e:
            print(json.dumps({"error": e.code, "description": e.description}), file=sys.stderr)
            sys.exit(1)
        json.dump({
            "access_token": tokens.access_token,
            "expires_in": tokens.raw.get("expires_in"),
            "client_endpoint": tokens.client_endpoint,
            "token_url": auth.oauth_url,
        }, sys.stdout, indent=2)
        return

    try:
        defaults = export_defaults()
        if args.date is None:
            args.date_from = args.date_from or defaults.date_from
            args.date_to = args.date_to or defaults.date_to
        with client_from_env() as client:
            if args.forms:
                forms = list_forms(client)
                json.dump({"count": len(forms), "items": forms}, sys.stdout, ensure_ascii=False, indent=2)
                return
            result = export_leads(
                client,
                form_id=args.form_id,
                form_name=None if args.form_id else (args.form_name or defaults.form_name),
                date=args.date,
                date_from=args.date_from,
                date_to=args.date_to,
                date_field=args.date_field,
                form_field=args.form_field,
                match=args.match,
                select=[f.strip() for f in args.select.split(",") if f.strip()] if args.select else None,
                limit=args.limit,
                contact_details=args.contact_details,
            )
    except ValueError as e:
        parser.error(str(e))
    except BitrixError as e:
        print(json.dumps({"error": e.code, "description": e.description}), file=sys.stderr)
        sys.exit(1)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
