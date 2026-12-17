"""Vacancy search URL builder and search results parser for hh.ru."""

from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Any

from patchright.async_api import Page

from app.browser.context import load_selectors
from app.hh.roles import expand_query_for_hh, is_vacancy_relevant

__all__ = ["SearchParser", "build_search_url", "expand_query_for_hh", "extract_hh_id_from_url", "is_vacancy_relevant"]

logger = logging.getLogger(__name__)


def build_search_url(
    query: str,
    region: int = 1,
    salary_from: int | None = None,
    experience: str | None = None,
    work_format: str | list[str] | None = None,
    page: int = 0,
    search_field: str | None = "name",
) -> str:
    """Construct filtered hh.ru search URL.

    Setting search_field='name' tells hh.ru to match query keywords strictly
    in vacancy titles, avoiding irrelevant vacancies that merely mention the word.
    """
    effective_text = expand_query_for_hh(query)
    params: dict[str, Any] = {
        "text": effective_text,
        "area": region,
        "page": page,
    }
    if search_field:
        params["search_field"] = search_field
    if salary_from is not None:
        params["salary"] = salary_from
        params["only_with_salary"] = "true"
    if experience is not None:
        params["experience"] = experience
    if work_format is not None:
        formats = [work_format] if isinstance(work_format, str) else work_format
        params["work_format"] = [value.upper() for value in formats]

    query_str = urllib.parse.urlencode(params, doseq=True)
    return f"https://hh.ru/search/vacancy?{query_str}"


def extract_hh_id_from_url(url: str) -> str:
    """Extract hh_id from a vacancy URL or href."""
    match = re.search(r"/vacancy/(\d+)", url)
    if match:
        return match.group(1)
    # Fallback to query params or hash
    cleaned = url.split("?")[0].rstrip("/").split("/")[-1]
    return cleaned if cleaned.isdigit() else url


class SearchParser:
    """Scrapes vacancy links, titles, employers, and compensation from search results."""

    def __init__(self) -> None:
        self.selectors = load_selectors()

    async def parse_search_page(self, page: Page) -> list[dict[str, Any]]:
        """Parse all vacancy snippets present on the current search results page."""
        vacancies: list[dict[str, Any]] = []

        # Find vacancy link elements using robust fallback selectors
        elements = await page.query_selector_all(
            "a[data-qa='serp-item__title'], a[href*='/vacancy/'], [data-qa='serp-item__title-link-wrapper']"
        )
        logger.info("Found %d candidate vacancy elements on search results page", len(elements))

        for el in elements:
            try:
                href = await el.get_attribute("href")
                title = (await el.inner_text()).strip()

                if not href:
                    a_tag = await el.query_selector("a[href*='/vacancy/'], a")
                    if a_tag:
                        href = await a_tag.get_attribute("href")
                        if not title:
                            title = (await a_tag.inner_text()).strip()

                if not href or "/vacancy/" not in href or not title:
                    continue

                full_url = urllib.parse.urljoin("https://hh.ru", href)
                hh_id = extract_hh_id_from_url(full_url)

                vacancies.append(
                    {
                        "hh_id": hh_id,
                        "title": title,
                        "url": full_url,
                        "company": "",
                        "salary": None,
                    }
                )
            except Exception as e:
                logger.debug("Failed parsing vacancy card snippet: %s", e)

        # Deduplicate by hh_id while maintaining order
        seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for v in vacancies:
            if v["hh_id"] not in seen:
                seen.add(v["hh_id"])
                deduped.append(v)

        return deduped
