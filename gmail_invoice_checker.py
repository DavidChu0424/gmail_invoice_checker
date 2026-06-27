
import argparse
import base64
import csv
import json
import os
import re
from dataclasses import dataclass, asdict
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd
from bs4 import BeautifulSoup
from pypdf import PdfReader

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build


# Gmail read-only scope: only reads mailbox data, does not modify or send mail.
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

# Taiwan invoice number format:
# 2 uppercase letters + 8 digits, e.g. AB12345678
INVOICE_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{2})[\s\-]?(\d{8})(?![A-Z0-9])")


@dataclass
class FoundInvoice:
    invoice_number: str
    subject: str
    sender: str
    date: str
    message_id: str
    source: str
    snippet: str


def load_config(path: str) -> Dict:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}. Copy config.example.json to config.json first."
        )
    return json.loads(config_path.read_text(encoding="utf-8"))


def get_gmail_service(credentials_file: str = "credentials.json", token_file: str = "token.json"):
    creds = None
    token_path = Path(token_file)

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            credentials_path = Path(credentials_file)
            if not credentials_path.exists():
                raise FileNotFoundError(
                    f"Missing {credentials_file}. Download OAuth Desktop credentials from Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)

        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds)


def b64url_decode(data: str) -> bytes:
    if not data:
        return b""
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def clean_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    return soup.get_text("\n", strip=True)


def decode_part_body(part: Dict) -> str:
    mime_type = part.get("mimeType", "")
    body_data = part.get("body", {}).get("data")

    if not body_data:
        return ""

    raw = b64url_decode(body_data)

    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        text = raw.decode(errors="replace")

    if mime_type == "text/html":
        return clean_html(text)
    return text


def walk_parts(payload: Dict) -> Iterable[Dict]:
    yield payload
    for part in payload.get("parts", []) or []:
        yield from walk_parts(part)


def extract_headers(payload: Dict) -> Dict[str, str]:
    headers = {}
    for h in payload.get("headers", []) or []:
        headers[h.get("name", "").lower()] = h.get("value", "")
    return headers


def normalize_invoice_number(text: str) -> str:
    text = text.upper().strip()
    text = re.sub(r"[\s\-]", "", text)
    return text


def extract_invoice_numbers(text: str) -> Set[str]:
    if not text:
        return set()
    text = text.upper()
    numbers = set()
    for match in INVOICE_RE.finditer(text):
        invoice_no = f"{match.group(1)}{match.group(2)}"
        numbers.add(invoice_no)
    return numbers


def read_pdf_text(pdf_bytes: bytes) -> str:
    # pypdf needs a file-like object
    import io

    text_parts = []
    reader = PdfReader(io.BytesIO(pdf_bytes))
    for page in reader.pages:
        try:
            text_parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(text_parts)


def get_attachment_bytes(service, message_id: str, attachment_id: str) -> bytes:
    att = (
        service.users()
        .messages()
        .attachments()
        .get(userId="me", messageId=message_id, id=attachment_id)
        .execute()
    )
    return b64url_decode(att.get("data", ""))


def list_message_ids(service, query: str, max_messages: int) -> List[str]:
    message_ids = []
    request = service.users().messages().list(userId="me", q=query, maxResults=min(max_messages, 500))

    while request is not None and len(message_ids) < max_messages:
        response = request.execute()
        for msg in response.get("messages", []):
            message_ids.append(msg["id"])
            if len(message_ids) >= max_messages:
                break
        request = service.users().messages().list_next(request, response)

    return message_ids


def extract_from_message(service, message_id: str, download_pdf_attachments: bool) -> List[FoundInvoice]:
    msg = service.users().messages().get(userId="me", id=message_id, format="full").execute()
    payload = msg.get("payload", {})
    headers = extract_headers(payload)

    subject = headers.get("subject", "")
    sender = headers.get("from", "")
    date = headers.get("date", "")
    snippet = msg.get("snippet", "")

    found: List[FoundInvoice] = []
    seen_pairs: Set[Tuple[str, str]] = set()

    # 1. Extract from text/plain and text/html bodies
    body_texts = []
    for part in walk_parts(payload):
        mime_type = part.get("mimeType", "")
        if mime_type in ("text/plain", "text/html"):
            body_texts.append(decode_part_body(part))

    body_text = "\n".join(body_texts)
    for invoice_no in extract_invoice_numbers(body_text):
        key = (invoice_no, "email_body")
        if key not in seen_pairs:
            found.append(FoundInvoice(
                invoice_number=invoice_no,
                subject=subject,
                sender=sender,
                date=date,
                message_id=message_id,
                source="email_body",
                snippet=snippet,
            ))
            seen_pairs.add(key)

    # 2. Extract from PDF attachments
    if download_pdf_attachments:
        for part in walk_parts(payload):
            filename = part.get("filename") or ""
            body = part.get("body", {}) or {}
            attachment_id = body.get("attachmentId")
            mime_type = part.get("mimeType", "")

            is_pdf = filename.lower().endswith(".pdf") or mime_type == "application/pdf"
            if not is_pdf or not attachment_id:
                continue

            try:
                pdf_bytes = get_attachment_bytes(service, message_id, attachment_id)
                pdf_text = read_pdf_text(pdf_bytes)
            except Exception as exc:
                print(f"[WARN] Failed to read PDF attachment: message_id={message_id}, file={filename}, error={exc}")
                continue

            for invoice_no in extract_invoice_numbers(pdf_text):
                source = f"pdf_attachment:{filename}"
                key = (invoice_no, source)
                if key not in seen_pairs:
                    found.append(FoundInvoice(
                        invoice_number=invoice_no,
                        subject=subject,
                        sender=sender,
                        date=date,
                        message_id=message_id,
                        source=source,
                        snippet=snippet,
                    ))
                    seen_pairs.add(key)

    return found


def load_target_invoices(path: str) -> pd.DataFrame:
    target_path = Path(path)
    if not target_path.exists():
        raise FileNotFoundError(f"Target file not found: {path}")

    if target_path.suffix.lower() in [".xlsx", ".xls"]:
        df = pd.read_excel(target_path)
    else:
        df = pd.read_csv(target_path)

    if "invoice_number" not in df.columns:
        raise ValueError("Target file must contain column: invoice_number")

    df["invoice_number"] = df["invoice_number"].astype(str).map(normalize_invoice_number)
    df = df[df["invoice_number"].str.match(r"^[A-Z]{2}\d{8}$", na=False)].copy()
    df = df.drop_duplicates(subset=["invoice_number"])
    return df


def compare_invoices(target_df: pd.DataFrame, found_df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    if found_df.empty:
        found_unique = pd.DataFrame(columns=[
            "invoice_number", "found_count", "subjects", "senders", "dates", "sources", "message_ids"
        ])
    else:
        found_unique = (
            found_df
            .groupby("invoice_number", as_index=False)
            .agg(
                found_count=("invoice_number", "size"),
                subjects=("subject", lambda s: " | ".join(sorted(set(map(str, s)))[:5])),
                senders=("sender", lambda s: " | ".join(sorted(set(map(str, s)))[:5])),
                dates=("date", lambda s: " | ".join(sorted(set(map(str, s)))[:5])),
                sources=("source", lambda s: " | ".join(sorted(set(map(str, s)))[:5])),
                message_ids=("message_id", lambda s: " | ".join(sorted(set(map(str, s)))[:5])),
            )
        )

    result = target_df.merge(found_unique, on="invoice_number", how="left")
    result["matched"] = result["found_count"].notna()
    result["found_count"] = result["found_count"].fillna(0).astype(int)

    found_set = set(found_unique["invoice_number"]) if not found_unique.empty else set()
    target_set = set(target_df["invoice_number"])
    extra_df = found_unique[found_unique["invoice_number"].isin(found_set - target_set)].copy()

    return result, extra_df


def write_outputs(
    result_df: pd.DataFrame,
    extra_df: pd.DataFrame,
    found_df: pd.DataFrame,
    output_excel: str,
    output_found_csv: str,
):
    result_df.to_excel(output_excel, index=False)
    found_df.to_csv(output_found_csv, index=False, encoding="utf-8-sig")

    with pd.ExcelWriter(output_excel, engine="openpyxl") as writer:
        result_df.to_excel(writer, sheet_name="target_compare", index=False)
        extra_df.to_excel(writer, sheet_name="found_not_in_target", index=False)
        found_df.to_excel(writer, sheet_name="all_found_records", index=False)


def main():
    parser = argparse.ArgumentParser(description="Compare invoice numbers found in Gmail with a target list.")
    parser.add_argument("--config", default="config.json", help="Config JSON path")
    parser.add_argument("--credentials", default="credentials.json", help="Google OAuth credentials JSON")
    parser.add_argument("--token", default="token.json", help="OAuth token cache path")
    args = parser.parse_args()

    config = load_config(args.config)

    gmail_query = config.get("gmail_query", "(發票 OR 電子發票 OR invoice) newer_than:180d")
    max_messages = int(config.get("max_messages", 500))
    target_file = config.get("target_file", "invoice_targets.csv")
    output_excel = config.get("output_excel", "invoice_compare_result.xlsx")
    output_found_csv = config.get("output_found_csv", "found_invoices.csv")
    download_pdf_attachments = bool(config.get("download_pdf_attachments", True))

    print(f"[INFO] Gmail query: {gmail_query}")
    print(f"[INFO] Max messages: {max_messages}")

    service = get_gmail_service(args.credentials, args.token)
    target_df = load_target_invoices(target_file)

    message_ids = list_message_ids(service, gmail_query, max_messages)
    print(f"[INFO] Found Gmail messages: {len(message_ids)}")

    all_found: List[FoundInvoice] = []
    for idx, message_id in enumerate(message_ids, start=1):
        print(f"[INFO] Processing {idx}/{len(message_ids)} message_id={message_id}")
        try:
            all_found.extend(extract_from_message(service, message_id, download_pdf_attachments))
        except Exception as exc:
            print(f"[WARN] Failed to process message_id={message_id}: {exc}")

    found_df = pd.DataFrame([asdict(x) for x in all_found])
    if found_df.empty:
        found_df = pd.DataFrame(columns=[
            "invoice_number", "subject", "sender", "date", "message_id", "source", "snippet"
        ])

    result_df, extra_df = compare_invoices(target_df, found_df)
    write_outputs(result_df, extra_df, found_df, output_excel, output_found_csv)

    matched_count = int(result_df["matched"].sum())
    missing_count = int((~result_df["matched"]).sum())
    extra_count = len(extra_df)

    print("=" * 80)
    print(f"[DONE] Target invoices: {len(result_df)}")
    print(f"[DONE] Matched: {matched_count}")
    print(f"[DONE] Missing: {missing_count}")
    print(f"[DONE] Found in Gmail but not in target: {extra_count}")
    print(f"[DONE] Excel report: {output_excel}")
    print(f"[DONE] Found CSV: {output_found_csv}")
    print("=" * 80)


if __name__ == "__main__":
    main()
