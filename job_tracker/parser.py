from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from email.utils import parseaddr
from html import unescape
from typing import Iterable
from urllib.parse import parse_qs, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from .gmail_client import EmailMessage


CONFIRMATION = "Applied"
REJECTION = "Rejected"
UNKNOWN = "Unknown"


@dataclass
class ParsedApplication:
    email_type: str
    insert_allowed: bool
    company_name: str | None
    job_id: str | None
    position: str | None
    job_link: str | None
    email_date: str | None
    source_message_id: str
    notes: str


JOB_ID_PATTERNS = [
    re.compile(
        r"\b(?:job|requisition|req|posting|position)\s*(?:id|number|no\.?|#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9_.-]{2,})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b[A-Za-z][A-Za-z0-9&.,'()/+ -]{3,}\s+-\s+(\d{4,})\b", re.IGNORECASE),
    re.compile(r"\b(JR[-_\s]?\d{4,})\b", re.IGNORECASE),
    re.compile(r"\b(R\d{5,})\b", re.IGNORECASE),
]

COMPANY_PATTERNS = [
    re.compile(r"\bthank you for applying (?:to|at)\s+([A-Z][A-Za-z0-9&.,' -]{2,60})", re.IGNORECASE),
    re.compile(r"\byour application (?:to|with|at)\s+([A-Z][A-Za-z0-9&.,' -]{2,60})", re.IGNORECASE),
    re.compile(r"\bcareer at\s+([A-Z][A-Za-z0-9&.,' -]{2,60})", re.IGNORECASE),
    re.compile(r"\bcompany\s*[:#-]\s*([A-Z][A-Za-z0-9&.,' -]{2,60})", re.IGNORECASE),
]

POSITION_PATTERNS = [
    re.compile(r"\b(?:position|role|job title)\s*[:#-]\s*([A-Za-z0-9&.,'()/+ -]{2,90})", re.IGNORECASE),
    re.compile(r"\bfor the position of\s+([A-Za-z0-9&.,'()/+ -]{2,90}?)(?:\s+-\s+\d{4,}|\s*\(|\.|\n)", re.IGNORECASE),
    re.compile(r"\bfor the\s+([A-Za-z0-9&.,'()/+ -]{2,90})\s+(?:position|role)", re.IGNORECASE),
    re.compile(r"\bsubmit your application for\s+([A-Za-z0-9&.,'()/+ -]{2,90}?)(?:\s*\(|\s+at\b|\.)", re.IGNORECASE),
    re.compile(r"\bapplication for\s+([A-Za-z0-9&.,'()/+ -]{2,90}?)(?:\s*\(|\s+at\b|\.)", re.IGNORECASE),
]


def parse_email(
    message: EmailMessage,
    confirmation_keywords: Iterable[str],
    rejection_keywords: Iterable[str],
    enable_link_enrichment: bool,
    link_timeout_seconds: int,
    max_links_to_fetch: int,
    logger: logging.Logger,
) -> ParsedApplication | None:
    html_text = _html_to_text(message.html_text)
    combined = "\n".join(
        part for part in [message.subject, message.snippet, message.plain_text, html_text] if part
    )

    email_type = classify_email(combined, confirmation_keywords, rejection_keywords)
    if email_type == UNKNOWN:
        return None

    links = extract_links(message.html_text + "\n" + message.plain_text)
    job_link = choose_job_link(links)
    job_id = extract_job_id(combined) or extract_job_id_from_links(links)
    company_name = extract_company_name(combined) or company_from_sender(message.sender)
    position = extract_position(combined) or position_from_link(job_link)

    if enable_link_enrichment and (not job_id or not company_name or not position):
        enriched = enrich_from_links(
            links[:max_links_to_fetch],
            timeout_seconds=link_timeout_seconds,
            logger=logger,
        )
        job_id = job_id or enriched.get("job_id")
        company_name = company_name or enriched.get("company_name")
        position = position or enriched.get("position")

    return ParsedApplication(
        email_type=email_type,
        insert_allowed=email_type == CONFIRMATION,
        company_name=_clean_company(company_name),
        job_id=_clean_job_id(job_id),
        position=_clean_value(position),
        job_link=job_link,
        email_date=message.date_iso,
        source_message_id=message.message_id,
        notes=f"Updated from Gmail message {message.message_id}",
    )


def classify_email(
    text: str,
    confirmation_keywords: Iterable[str],
    rejection_keywords: Iterable[str],
) -> str:
    lowered = text.lower()
    if any(keyword.lower() in lowered for keyword in confirmation_keywords):
        return CONFIRMATION
    if any(keyword.lower() in lowered for keyword in rejection_keywords):
        return REJECTION
    return UNKNOWN


def extract_job_id(text: str) -> str | None:
    for pattern in JOB_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return None


def extract_job_id_from_links(links: list[str]) -> str | None:
    preferred_params = [
        "jobid",
        "job_id",
        "jobseqno",
        "requisitionid",
        "requisition_id",
        "reqid",
        "postingid",
    ]

    for link in links:
        parsed = urlparse(link)
        params = {key.lower(): val for key, val in parse_qs(parsed.query).items()}
        for key in preferred_params:
            if key in params and params[key]:
                return params[key][0]

        path = unquote(parsed.path)
        match = re.search(r"/(?:jobs?|job)/([A-Za-z0-9_.-]{5,})", path, re.IGNORECASE)
        if match:
            return match.group(1)
        match = re.search(r"\b(JR[-_]\d{4,}|R\d{5,}|[0-9a-f]{8}-[0-9a-f-]{20,})\b", path, re.IGNORECASE)
        if match:
            return match.group(1)

    return None


def extract_company_name(text: str) -> str | None:
    for pattern in COMPANY_PATTERNS:
        match = pattern.search(text)
        if match:
            return _trim_sentence(match.group(1))
    return None


def extract_position(text: str) -> str | None:
    for pattern in POSITION_PATTERNS:
        match = pattern.search(text)
        if match:
            return _trim_sentence(match.group(1))
    return None


def extract_links(raw_text: str) -> list[str]:
    soup = BeautifulSoup(raw_text or "", "html.parser")
    links = [a["href"] for a in soup.find_all("a", href=True)]
    links.extend(re.findall(r"https?://[^\s<>)\"']+", raw_text or ""))

    seen: set[str] = set()
    unique_links: list[str] = []
    for link in links:
        cleaned = unescape(link).strip().rstrip(".,)")
        if cleaned.startswith("http") and cleaned not in seen:
            seen.add(cleaned)
            unique_links.append(cleaned)
    return unique_links


def choose_job_link(links: list[str]) -> str | None:
    if not links:
        return None

    priority_terms = ("job", "career", "workday", "greenhouse", "lever", "apply", "requisition")
    for link in links:
        if any(term in link.lower() for term in priority_terms):
            return link
    return links[0]


def enrich_from_links(
    links: list[str],
    timeout_seconds: int,
    logger: logging.Logger,
) -> dict[str, str]:
    for link in links:
        try:
            response = requests.get(
                link,
                timeout=timeout_seconds,
                headers={"User-Agent": "Mozilla/5.0 job-application-tracker/1.0"},
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.debug("Could not enrich from %s: %s", link, exc)
            continue

        soup = BeautifulSoup(response.text, "html.parser")
        page_text = soup.get_text(" ", strip=True)
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        og_site = _meta_content(soup, "og:site_name")
        og_title = _meta_content(soup, "og:title")

        return {
            "job_id": extract_job_id(page_text) or extract_job_id_from_links([link]) or "",
            "company_name": og_site or company_from_link(link) or "",
            "position": _trim_sentence(og_title or title) or "",
        }
    return {}


def company_from_sender(sender: str) -> str | None:
    _, email_addr = parseaddr(sender)
    domain = email_addr.split("@")[-1].lower() if "@" in email_addr else ""
    if not domain:
        return None

    blocked = {
        "careers",
        "donotreply",
        "email",
        "gmail",
        "googlemail",
        "jobs",
        "mail",
        "no-reply",
        "noreply",
        "notifications",
        "recruiting",
    }
    parts = domain.split(".")
    meaningful = [part for part in parts if part not in {"com", "co", "in", "org", "net", "io"}]
    for part in reversed(meaningful):
        if part not in blocked and len(part) > 2:
            return part.title()
    return None


def company_from_link(link: str) -> str | None:
    host = urlparse(link).hostname or ""
    parts = [part for part in host.split(".") if part not in {"www", "com", "co", "in", "org", "net", "io"}]
    if parts:
        return parts[-1].replace("-", " ").title()
    return None


def position_from_link(link: str | None) -> str | None:
    if not link:
        return None
    path = unquote(urlparse(link).path)
    candidate = path.strip("/").split("/")[-1]
    candidate = re.sub(r"[_-]+", " ", candidate)
    if len(candidate) >= 4 and not re.fullmatch(r"[A-Fa-f0-9-]{8,}", candidate):
        return candidate.title()
    return None


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    return BeautifulSoup(html, "html.parser").get_text("\n", strip=True)


def _meta_content(soup: BeautifulSoup, property_name: str) -> str | None:
    tag = soup.find("meta", attrs={"property": property_name})
    if tag and tag.get("content"):
        return str(tag["content"]).strip()
    return None


def _trim_sentence(value: str | None) -> str | None:
    if not value:
        return None
    value = re.split(r"[\n\r|•]", value)[0]
    value = re.sub(r"\s{2,}", " ", value).strip(" .:-")
    return value[:120] if value else None


def _clean_value(value: str | None) -> str | None:
    if not value:
        return None
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _clean_company(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    cleaned = re.split(r"\s+(?:and|but|where|which)\b|,|&(?:#39|apos);", cleaned, maxsplit=1, flags=re.IGNORECASE)[0]
    return _clean_value(cleaned)


def _clean_job_id(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    return cleaned.strip("#: ")
