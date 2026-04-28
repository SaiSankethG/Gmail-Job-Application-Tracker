from __future__ import annotations

import json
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
    location: str | None
    work_type: str | None
    salary: str | None
    email_date: str | None
    source_message_id: str
    notes: str


JOB_ID_PATTERNS = [
    re.compile(
        r"\b(?:job|requisition|req|posting|position)\s*(?:id|number|no\.?|#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9_.-]{2,})\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:,|\s+-\s+)\s*(\d{6,})\b", re.IGNORECASE),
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
    location = extract_location(combined)
    work_type = extract_work_type(combined)
    salary = extract_salary(combined)

    if enable_link_enrichment and (not job_id or not company_name or not position or not location or not work_type or not salary):
        enriched = enrich_from_links(
            links[:max_links_to_fetch],
            timeout_seconds=link_timeout_seconds,
            logger=logger,
        )
        job_id = job_id or enriched.get("job_id")
        company_name = company_name or enriched.get("company_name")
        position = position or enriched.get("position")
        location = location or enriched.get("location")
        work_type = work_type or enriched.get("work_type")
        salary = salary or enriched.get("salary")

    return ParsedApplication(
        email_type=email_type,
        insert_allowed=email_type == CONFIRMATION,
        company_name=_clean_company(company_name),
        job_id=_clean_job_id(job_id),
        position=_clean_position(position),
        job_link=job_link,
        location=_clean_location(location),
        work_type=_clean_work_type(work_type),
        salary=_clean_salary(salary),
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
    if any(keyword.lower() in lowered for keyword in rejection_keywords):
        return REJECTION
    if any(keyword.lower() in lowered for keyword in confirmation_keywords):
        return CONFIRMATION
    return UNKNOWN


def extract_job_id(text: str) -> str | None:
    for pattern in JOB_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            candidate = match.group(1)
            if _looks_like_job_id(candidate):
                return candidate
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


def extract_location(text: str) -> str | None:
    patterns = [
        r"\b(?:location|job location|primary location)\s*[:#-]\s*([A-Za-z0-9,./()& -]{2,90})",
        r"\b(?:based in|located in)\s+([A-Za-z][A-Za-z0-9,./()& -]{2,90})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return _trim_sentence(match.group(1))
    return None


def extract_work_type(text: str) -> str | None:
    lowered = text.lower()
    if re.search(r"\bhybrid\b", lowered):
        return "Hybrid"
    if re.search(r"\bremote\b|work from home|wfh", lowered):
        return "Remote"
    if re.search(r"\bonsite\b|on-site|in office", lowered):
        return "On-site"
    return None


def extract_salary(text: str) -> str | None:
    patterns = [
        r"\b(?:salary|compensation|pay range|ctc)\s*[:#-]\s*([^\n]{4,100})",
        r"(?:₹|INR|USD|\$)\s?[0-9][0-9,]*(?:\s?[-–]\s?(?:₹|INR|USD|\$)?\s?[0-9][0-9,]*)?(?:\s?(?:LPA|lakhs?|per annum|/year|annually|PA))?",
        r"Rs\.?\s+[0-9][0-9,]*(?:\s?[-–]\s?Rs\.?\s+[0-9][0-9,]*)?(?:\s?(?:LPA|lakhs?|per annum|/year|annually|PA))?",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = match.group(1) if match.lastindex else match.group(0)
            return _trim_sentence(value)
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
        enriched = enrich_single_link(link, timeout_seconds, logger)
        if enriched:
            return enriched
    return {}


def enrich_single_link(
    link: str,
    timeout_seconds: int,
    logger: logging.Logger,
) -> dict[str, str]:
    if _is_low_confidence_enrichment_link(link):
        logger.debug("Skipping low-confidence enrichment link: %s", link)
        return {}

    try:
        response = requests.get(
            link,
            timeout=timeout_seconds,
            headers={"User-Agent": "Mozilla/5.0 job-application-tracker/1.0"},
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.debug("Could not enrich from %s: %s", link, exc)
        return {}

    soup = BeautifulSoup(response.text, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    og_site = _meta_content(soup, "og:site_name")
    og_title = _meta_content(soup, "og:title")

    structured = _extract_structured_job_fields(soup)
    return {
        "job_id": _clean_job_id(extract_job_id(page_text) or extract_job_id_from_links([link]) or "") or "",
        "company_name": _clean_company(structured.get("company_name") or og_site or company_from_link(link) or "") or "",
        "position": _clean_position(structured.get("position") or _trim_sentence(og_title or title) or "") or "",
        "location": _clean_location(structured.get("location") or extract_location(page_text) or "") or "",
        "work_type": _clean_work_type(structured.get("work_type") or extract_work_type(page_text) or "") or "",
        "salary": _clean_salary(structured.get("salary") or extract_salary(page_text) or "") or "",
    }


def _is_low_confidence_enrichment_link(link: str) -> bool:
    host = (urlparse(link).hostname or "").lower()
    low_confidence_hosts = (
        "eightfold.ai",
        "facebook.com",
        "linkedin.com",
        "accounts.google.com",
    )
    return any(host == domain or host.endswith(f".{domain}") for domain in low_confidence_hosts)


def _extract_structured_job_fields(soup: BeautifulSoup) -> dict[str, str]:
    fields: dict[str, str] = {}
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = tag.string or tag.get_text()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for item in _iter_jsonld_items(payload):
            if not isinstance(item, dict):
                continue
            item_type = item.get("@type")
            if isinstance(item_type, list):
                is_job = any(str(value).lower() == "jobposting" for value in item_type)
            else:
                is_job = str(item_type).lower() == "jobposting"
            if not is_job:
                continue
            fields["position"] = _clean_value(str(item.get("title", ""))) or fields.get("position", "")
            fields["location"] = _structured_location(item.get("jobLocation")) or fields.get("location", "")
            fields["work_type"] = _structured_work_type(item.get("jobLocationType")) or fields.get("work_type", "")
            fields["salary"] = _structured_salary(item.get("baseSalary")) or fields.get("salary", "")
            hiring_org = item.get("hiringOrganization")
            if isinstance(hiring_org, dict):
                fields["company_name"] = _clean_value(str(hiring_org.get("name", ""))) or fields.get("company_name", "")
    return fields


def _iter_jsonld_items(payload: object):
    if isinstance(payload, list):
        for item in payload:
            yield from _iter_jsonld_items(item)
    elif isinstance(payload, dict):
        graph = payload.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                yield from _iter_jsonld_items(item)
        else:
            yield payload


def _structured_location(value: object) -> str | None:
    if isinstance(value, list):
        locations = [_structured_location(item) for item in value]
        return "; ".join(location for location in locations if location) or None
    if not isinstance(value, dict):
        return None
    address = value.get("address")
    if isinstance(address, dict):
        parts = [
            address.get("addressLocality"),
            address.get("addressRegion"),
            address.get("addressCountry"),
        ]
        return _clean_location(", ".join(str(part) for part in parts if part))
    return _clean_location(str(value.get("name", "")))


def _structured_work_type(value: object) -> str | None:
    if not value:
        return None
    raw = " ".join(str(item) for item in value) if isinstance(value, list) else str(value)
    return extract_work_type(raw)


def _structured_salary(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    amount = value.get("value")
    currency = value.get("currency") or ""
    if isinstance(amount, dict):
        min_value = amount.get("minValue")
        max_value = amount.get("maxValue")
        unit = amount.get("unitText") or ""
        if min_value and max_value:
            return _clean_salary(f"{currency} {min_value} - {max_value} {unit}")
        if amount.get("value"):
            return _clean_salary(f"{currency} {amount.get('value')} {unit}")
    return None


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
    cleaned = re.split(
        r"\s+(?:and|but|where|which|unfortunately)\b|,|&(?:#39|apos);",
        cleaned,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return _clean_value(cleaned.rstrip("."))


def _clean_position(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    cleaned = re.sub(r"\s*,\s*\d{6,}\s*$", "", cleaned)
    return _clean_value(cleaned)


def _looks_like_job_id(value: str | None) -> bool:
    if not value:
        return False
    return bool(re.search(r"\d", value))


def _clean_location(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    cleaned = re.split(
        r"\b(?:hybrid|remote|onsite|on-site|salary|compensation|work type|job type)\b|[.;]",
        cleaned,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip(" ,-:")
    lowered = cleaned.lower()
    if any(blocked in lowered for blocked in ("privacy", "cookie", "terms", "apply now", "sign in")):
        return None
    if len(cleaned) > 120:
        return None
    return cleaned


def _clean_work_type(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if "hybrid" in lowered:
        return "Hybrid"
    if "remote" in lowered or "work from home" in lowered or "wfh" in lowered:
        return "Remote"
    if "onsite" in lowered or "on-site" in lowered or "in office" in lowered:
        return "On-site"
    return None


def _clean_salary(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    if len(cleaned) > 120:
        return None
    if not re.search(r"\d", cleaned):
        return None
    if re.fullmatch(r"(?i)rs\s*0", cleaned):
        return None
    return cleaned


def _clean_job_id(value: str | None) -> str | None:
    cleaned = _clean_value(value)
    if not cleaned:
        return None
    cleaned = cleaned.strip("#: ")
    return cleaned if _looks_like_job_id(cleaned) else None
