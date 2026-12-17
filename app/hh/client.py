"""HH.ru interaction client: vacancy inspection, cover letter entry, and application submission."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from patchright.async_api import Page
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.state import user_state
from app.behavior.mimic import (
    delay_between_applies,
    human_click,
    human_typing,
    imitate_reading,
    random_pause,
)
from app.browser.context import BrowserManager, load_selectors
from app.captcha.solver import PaddleOCRSolver
from app.config import get_settings
from app.cover_letter.generator import CoverLetterGenerator
from app.hh.questionnaire import QuestionnaireSolver
from app.db.models import Application, ApplicationStatus, SearchDecision, User, Vacancy, VacancyStatus
from app.db.repositories import (
    create_application,
    get_setting,
    get_vacancy_by_hh_id,
    update_application_status,
    update_vacancy_status,
    upsert_daily_stats,
    upsert_vacancy,
)
from app.hh.roles import parse_roles
from app.hh.hybrid import format_rejection, load_policy, personal_resume, record
from app.hh.parser import SearchParser, build_search_url

logger = logging.getLogger(__name__)


class HHClient:
    """Automates searching, inspecting, and applying to vacancies on hh.ru."""

    def __init__(
        self,
        browser_manager: BrowserManager,
        user_id: int = 1,
        auth_key: str | None = None,
        scope: str | None = None,
        target_salary: str = "180000",
    ) -> None:
        self.browser_manager = browser_manager
        self.user_id = user_id or getattr(browser_manager, "user_id", 1) or 1
        self.settings = get_settings()
        self.selectors = load_selectors()
        self.filtered = False
        self.parser = SearchParser()
        self.has_search_results = False
        self.target_salary = target_salary
        self.captcha_solver = PaddleOCRSolver(auth_key=auth_key, scope=scope)
        self.letter_generator = CoverLetterGenerator(auth_key=auth_key, scope=scope)
        self.questionnaire_solver = QuestionnaireSolver(auth_key=auth_key, scope=scope)

    async def _search_profile(self, session: AsyncSession) -> tuple[str, int]:
        # Read columns directly so a cached User cannot override a recent edit.
        row = (await session.execute(
            select(User.search_query, User.search_region).where(User.id == self.user_id)
        )).one()
        return row.search_query, row.search_region

    async def search_and_collect(
        self, session: AsyncSession, page_num: int = 0
    ) -> list[Vacancy]:
        """Navigate to search results and upsert new vacancies into the database."""
        query, region = await self._search_profile(session)
        self.has_search_results = False
        if not parse_roles(query):
            return []
        page = await self.browser_manager.get_page()
        salary_raw = await get_setting(session, self.user_id, "salary_from")
        salary_from = int(salary_raw) if salary_raw else self.settings.salary_from
        exp = await get_setting(session, self.user_id, "experience") or self.settings.experience
        policy = await load_policy(session, self.user_id)

        url = build_search_url(
            query=policy.query(query),
            region=region,
            salary_from=salary_from,
            experience=exp,
            work_format=policy.formats,
            search_field=None if policy.mode == "extended" else "name",
            page=page_num,
        )

        logger.info("Opening search URL for user #%d: %s", self.user_id, url)
        user_state(self.user_id).set_running(action=f"Поиск вакансий: {query} (стр. {page_num})")

        try:
            await page.goto(url, wait_until="domcontentloaded")
        except Exception as nav_err:
            err_str = str(nav_err).lower()
            if "crash" in err_str or "target" in err_str or "closed" in err_str:
                logger.warning("Browser crashed on search goto. Restarting browser and retrying once...")
                page = await self.browser_manager.restart()
                await page.goto(url, wait_until="domcontentloaded")
            else:
                raise nav_err

        await random_pause(min_s=2.0, max_s=4.0)

        raw_items = await self.parser.parse_search_page(page)
        self.has_search_results = bool(raw_items)
        collected_vacancies: list[Vacancy] = []

        reset_at = await get_setting(session, self.user_id, "search_reset_at")
        for item in raw_items:
            title = item.get("title", "")
            rejection = policy.check(query, title)
            if rejection:
                await record(session, self.user_id, item["hh_id"], title, *rejection)
                continue

            vac = await upsert_vacancy(
                session,
                user_id=self.user_id,
                hh_id=item["hh_id"],
                title=item["title"],
                company=item.get("company", ""),
                description="",
                url=item["url"],
                salary=item.get("salary"),
            )
            if reset_at and vac.status == VacancyStatus.skipped:
                previous = await session.get(SearchDecision, (self.user_id, vac.hh_id))
                if not previous or previous.checked_at.replace(tzinfo=timezone.utc) < datetime.fromisoformat(reset_at):
                    vac.title = title
                    vac.status = VacancyStatus.new
            collected_vacancies.append(vac)

        await session.commit()
        logger.info("Saved/updated %d relevant vacancies from search for user #%d", len(collected_vacancies), self.user_id)
        return collected_vacancies

    async def _is_response_successful(self, page: Page, vacancy_hh_id: str) -> bool:
        """Check if vacancy response was accepted via multiple resilient signals without selector errors."""
        # If captcha is visible, the application is blocked and not yet successful
        if await self.captcha_solver.detect_captcha(page):
            return False

        # If error retry modal is visible ("Ваш отклик не завершился"), response is not yet successful
        for r_sel in ["button:has-text('Повторить отклик')", "button:has-text('Повторить')"]:
            try:
                r_el = await page.query_selector(r_sel)
                if r_el and await r_el.is_visible():
                    return False
            except Exception:
                pass

        signals = [
            "[data-qa='vacancy-response-already-applied']",
            "[data-qa='vacancy-response-link-view-topic']",
            "[data-qa='cover-letter-after-send snackbar']",
            "[data-qa='vacancy-response-letter-informer']",
            "[data-qa*='already-applied']",
            "[data-qa*='view-topic']",
            "[data-qa*='responded']",
            ":has-text('Вы откликнулись')",
            ":has-text('Отклик отправлен')",
            ":has-text('отклик отправлен')",
            ":has-text('Отклик доставлен')",
            ":has-text('Резюме отправлено')",
        ]
        for sel in signals:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                continue

        # Visible page text check (uses inner_text to avoid matching hidden <script> translation dictionaries)
        try:
            body_text = await page.inner_text("body")
            lower = body_text.lower()
            if any(
                p in lower
                for p in ["вы откликнулись", "отклик отправлен", "отклик доставлен", "резюме отправлено"]
            ):
                return True
        except Exception:
            pass

        # Redirect check: if returned to /vacancy/{id} and no response modal is present
        try:
            if "vacancy_response" not in page.url and vacancy_hh_id in page.url:
                for sel in [
                    "[data-qa='vacancy-response-already-applied']",
                    "[data-qa='vacancy-response-link-view-topic']",
                ]:
                    el = await page.query_selector(sel)
                    if el and await el.is_visible():
                        return True
        except Exception:
            pass

        return False

    async def _reject(self, session, vacancy, category, reason, score=None, threshold=None):
        await record(session, self.user_id, vacancy.hh_id, vacancy.title,
                     category, reason, score, threshold)
        user_state(self.user_id).event(f"Вакансия {vacancy.hh_id} пропущена ({category})",
                                       "ERROR" if category == "error" else "INFO")
        self.filtered = category != "error"
        status = VacancyStatus.skipped if self.filtered else VacancyStatus.manual
        await update_vacancy_status(session, vacancy.id, status)
        await session.commit()
        return False

    async def apply_to_vacancy(
        self, session: AsyncSession, vacancy: Vacancy, stop_event: asyncio.Event | None = None
    ) -> bool:
        """Process a single vacancy: inspect, generate letter, submit application, solve captcha."""
        user_state(self.user_id).set_running(
            action="Анализ описания вакансии", vacancy=f"{vacancy.title} ({vacancy.company})"
        )

        logger.info("Processing vacancy #%s: %s (%s)", vacancy.hh_id, vacancy.title, vacancy.url)

        # 0. Check title relevance and stop words before spending tokens or browser actions
        query, region = await self._search_profile(session)
        self.filtered = False
        policy = await load_policy(session, self.user_id)
        rejection = policy.check(query, vacancy.title)
        if rejection:
            return await self._reject(session, vacancy, *rejection)

        page = await self.browser_manager.get_page()
        try:
            try:
                await page.goto(vacancy.url, wait_until="domcontentloaded")
            except Exception as nav_err:
                err_str = str(nav_err).lower()
                if "crash" in err_str or "target" in err_str or "closed" in err_str:
                    logger.warning(
                        "Browser crashed on navigation to #%s. Restarting browser and retrying once...",
                        vacancy.hh_id,
                    )
                    page = await self.browser_manager.restart()
                    await page.goto(vacancy.url, wait_until="domcontentloaded")
                else:
                    raise nav_err

            await random_pause(min_s=2.0, max_s=4.0)

            # 1. Update company and description details from full page if missing
            vac_cfg = self.selectors.get("vacancy", {})
            title_el = await page.query_selector(vac_cfg.get("title", "[data-qa='vacancy-title']"))
            if not title_el:
                return await self._reject(session, vacancy, "error", "Не удалось прочитать заголовок")
            vacancy.title = (await title_el.inner_text()).strip()

            comp_el = await page.query_selector(
                vac_cfg.get("company", "[data-qa='vacancy-company-name']")
            )
            if comp_el:
                vacancy.company = (await comp_el.inner_text()).strip()

            desc_el = await page.query_selector(
                vac_cfg.get("description", "[data-qa='vacancy-description']")
            )
            vacancy.description = (await desc_el.inner_text()).strip() if desc_el else ""
            fmt_el = await page.query_selector(vac_cfg["work_format"])
            label = await fmt_el.inner_text() if fmt_el else ""

            sal_el = await page.query_selector(
                vac_cfg.get("salary", "[data-qa='vacancy-salary']")
            )
            if sal_el:
                vacancy.salary = (await sal_el.inner_text()).strip()

            await session.commit()

            # The live title or the user's search may have changed since collection.
            if (query, region) != await self._search_profile(session):
                self.filtered = True
                return False
            policy = await load_policy(session, self.user_id)
            rejection = format_rejection(label, policy.formats)
            if rejection:
                return await self._reject(session, vacancy, *rejection)
            if not vacancy.description:
                return await self._reject(session, vacancy, "error", "Описание недоступно")
            rejection = policy.check(query, vacancy.title, vacancy.description)
            if rejection:
                return await self._reject(session, vacancy, *rejection)

            # 2. Check if already applied
            already_applied_sel = vac_cfg.get(
                "already_applied", "[data-qa='vacancy-response-already-applied']"
            )
            already_applied = await page.query_selector(already_applied_sel)
            if already_applied and await already_applied.is_visible():
                logger.info("Already applied to vacancy #%s earlier. Skipping.", vacancy.hh_id)
                await record(session, self.user_id, vacancy.hh_id, vacancy.title, "already", "Отклик уже отправлен")
                self.filtered = True
                await update_vacancy_status(session, vacancy.id, VacancyStatus.applied)
                await session.commit()
                return False

            # 3. Reading imitation: scroll through description naturally
            await imitate_reading(page, desc_el)

            resume_text = await personal_resume(session, self.user_id)
            if policy.use_ai and not resume_text:
                return await self._reject(session, vacancy, "error", "Для оценки нужно резюме")
            user_state(self.user_id).set_running(
                action="Проверка соответствия и подготовка письма",
                vacancy=f"{vacancy.title} ({vacancy.company})",
            )
            score = threshold = None
            reason = "Пройдены локальные фильтры"
            try:
                if policy.use_ai:
                    assessment = await self.letter_generator.assess(
                        session, query, vacancy, resume_text, policy.threshold
                    )
                    score, threshold = assessment.score, policy.threshold
                    reason, cover_letter = assessment.reason, assessment.letter
                else:
                    cover_letter = await self.letter_generator.generate(
                        vacancy_title=vacancy.title, company=vacancy.company,
                        description=vacancy.description, resume_text=resume_text, session=session
                    )
            except Exception:
                return await self._reject(session, vacancy, "error", "Ошибка оценки или подготовки письма")

            # A user can edit the profile while the model is working.
            await session.commit()
            if await self._search_profile(session) != (query, region) or (
                await load_policy(session, self.user_id) != policy
                or await personal_resume(session, self.user_id) != resume_text
                or (stop_event and stop_event.is_set())
            ):
                self.filtered = True
                return False
            if score is not None and score < threshold:
                return await self._reject(session, vacancy, "low", reason, score, threshold)
            await record(session, self.user_id, vacancy.hh_id, vacancy.title,
                         "passed", reason, score, threshold)

            # 5. Create pending application record
            application = await create_application(
                session, user_id=vacancy.user_id, vacancy_id=vacancy.id, cover_letter=cover_letter
            )
            await session.commit()

            # 6. Click Apply button
            apply_btn_sel = vac_cfg.get(
                "apply_button",
                "[data-qa='vacancy-response-link-top'], [data-qa='vacancy-response-link-bottom'], [data-qa='vacancy-response-link-view'], button:has-text('Откликнуться'), a:has-text('Откликнуться'), [data-qa*='response-link'], [data-qa*='apply']",
            )
            apply_btn = await page.query_selector(apply_btn_sel)
            if not apply_btn:
                logger.warning("Apply button not found on page for vacancy #%s", vacancy.hh_id)
                await update_application_status(session, application.id, ApplicationStatus.manual)
                await update_vacancy_status(session, vacancy.id, VacancyStatus.manual)
                await session.commit()
                return False

            user_state(self.user_id).set_running(
                action="Отклик на вакансию", vacancy=vacancy.title
            )
            await human_click(page, apply_btn)
            await random_pause(min_s=1.5, max_s=2.5)

            # Ensure apply click triggered on mobile view (if button still visible and no popup/redirect, retry with force)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=2000)
            except Exception:
                pass

            try:
                still_apply = await page.query_selector(apply_btn_sel)
                if still_apply and await still_apply.is_visible():
                    modal = await page.query_selector(
                        "[class*='bottom-sheet'], [class*='modal'], [data-qa*='popup'], [data-qa*='responded']"
                    )
                    if not modal and "vacancy_response" not in page.url:
                        logger.info("Retrying click on Apply button directly...")
                        try:
                            await still_apply.click(force=True)
                            await random_pause(min_s=1.5, max_s=2.5)
                        except Exception:
                            pass
            except Exception as e:
                logger.debug("Page navigated or execution context reset after apply click: %s", e)

            # Close minor nuisance surveys / post-apply survey sheets if present
            for survey_btn_sel in [
                "button:has-text('Сохранить и продолжить')",
                "[data-qa='additional-data-collector__popup-close']",
            ]:
                try:
                    s_btn = await page.query_selector(survey_btn_sel)
                    if s_btn and await s_btn.is_visible():
                        await s_btn.click()
                        await asyncio.sleep(0.5)
                        break
                except Exception:
                    pass

            # 7. Immediate CAPTCHA check: if hh.ru presented a challenge, solve or abort immediately
            if await self.captcha_solver.detect_captcha(page):
                user_state(self.user_id).set_running(
                    action="Обнаружена CAPTCHA: попытка решения...", vacancy=vacancy.title
                )
                logger.info("CAPTCHA detected on vacancy #%s. Attempting solve...", vacancy.hh_id)
                solved = await self.captcha_solver.solve_captcha(page, application.id, session)
                if not solved:
                    logger.error(
                        "CAPTCHA cannot be resolved automatically for vacancy #%s. "
                        "Marking vacancy as manual. (Run 'python login.py' to clear checkpoint in browser).",
                        vacancy.hh_id,
                    )
                    await self.browser_manager.capture_screenshot(
                        name_prefix=f"captcha_failed_{vacancy.hh_id}"
                    )
                    await update_application_status(
                        session, application.id, ApplicationStatus.manual
                    )
                    await update_vacancy_status(session, vacancy.id, VacancyStatus.manual)
                    await session.commit()
                    return False
                logger.info("✓ CAPTCHA successfully resolved for vacancy #%s", vacancy.hh_id)
                await random_pause(min_s=1.5, max_s=2.5)

            # 8. Employer Questionnaire & Test Solving (LLM)
            has_questions = await self.questionnaire_solver.detect_questions(page)
            if has_questions:
                user_state(self.user_id).set_running(
                    action="Ответы на тест/вопросы работодателя (LLM)",
                    vacancy=f"{vacancy.title} ({vacancy.company})",
                )
                logger.info(
                    "Employer questionnaire/test detected for vacancy #%s. Answering with LLM...",
                    vacancy.hh_id,
                )
                target_salary = (
                    await get_setting(session, vacancy.user_id, "target_salary")
                    or self.target_salary
                    or getattr(self.settings, "target_salary", "180000")
                    or "180000"
                )
                await self.questionnaire_solver.solve_all_questions(
                    page=page,
                    vacancy_title=vacancy.title,
                    company=vacancy.company,
                    resume_text=resume_text,
                    target_salary=target_salary,
                )
                await random_pause(min_s=1.0, max_s=2.0)

            # 9. Fill and submit cover letter
            letter_attached = False
            if cover_letter:
                letter_attached = await self._try_attach_cover_letter(
                    page=page,
                    cover_letter=cover_letter,
                    vacancy=vacancy,
                    application=application,
                    session=session,
                    has_questions=has_questions,
                    max_polls=16,
                )

            # 10. STRICT VERIFICATION & SUBMISSION LOOP
            # On hh.ru, solving a CAPTCHA bottom sheet does NOT auto-submit the underlying form!
            # The bot must re-click the submit button after CAPTCHA is solved until response is confirmed.
            is_successful = await self._is_response_successful(page, vacancy.hh_id)

            for cycle in range(3):
                if is_successful:
                    break

                # Step A: If CAPTCHA is currently active, solve it first
                if await self.captcha_solver.detect_captcha(page):
                    user_state(self.user_id).set_running(
                        action="Обнаружена CAPTCHA: решение...", vacancy=vacancy.title
                    )
                    logger.info("CAPTCHA detected for #%s (cycle %d). Attempting solve...", vacancy.hh_id, cycle + 1)
                    solved = await self.captcha_solver.solve_captcha(page, application.id, session)
                    if not solved:
                        logger.warning("CAPTCHA solve failed for #%s in cycle %d", vacancy.hh_id, cycle + 1)
                        break
                    await random_pause(min_s=1.5, max_s=2.5)
                    is_successful = await self._is_response_successful(page, vacancy.hh_id)
                    if is_successful:
                        break

                # Step A1: Check for "Повторить отклик" / "Повторить" error modal button
                retry_btn = None
                for r_sel in [
                    "button:has-text('Повторить отклик')",
                    "button:has-text('Повторить')",
                    "[data-qa*='retry']",
                ]:
                    try:
                        r_el = await page.query_selector(r_sel)
                        if r_el and await r_el.is_visible():
                            retry_btn = r_el
                            break
                    except Exception:
                        continue

                if retry_btn:
                    logger.info("Модальное окно 'Отклик не завершился'. Нажатие кнопки 'Повторить' для #%s...", vacancy.hh_id)
                    await human_click(page, retry_btn)
                    await random_pause(min_s=2.5, max_s=4.0)
                    if await self.captcha_solver.detect_captcha(page):
                        await self.captcha_solver.solve_captcha(page, application.id, session)
                    is_successful = await self._is_response_successful(page, vacancy.hh_id)
                    if is_successful:
                        break

                # Step B: Check if form submit button or apply link is still visible on page
                submit_candidate = None
                for candidate_sel in [
                    "[data-qa='vacancy-response-submit-popup']",
                    "[data-qa='vacancy-response-letter-submit']",
                    "[data-qa='vacancy-response-submit']",
                    "[data-qa='vacancy-response-link-top']",
                    "[data-qa='vacancy-response-link-bottom']",
                    "button:has-text('Откликнуться')",
                    "button:has-text('Отправить')",
                    "a:has-text('Откликнуться')",
                    "a:has-text('Отправить')",
                ]:
                    try:
                        cand = await page.query_selector(candidate_sel)
                        if cand and await cand.is_visible():
                            txt = (await cand.inner_text()).strip().lower()
                            if "откликнуться" in txt or "отправить" in txt:
                                submit_candidate = cand
                                break
                    except Exception:
                        continue

                if submit_candidate:
                    logger.info("Submit/apply button still visible for #%s. Clicking (cycle %d)...", vacancy.hh_id, cycle + 1)
                    await human_click(page, submit_candidate)
                    await random_pause(min_s=2.5, max_s=4.0)

                    # Solve captcha if it appeared immediately after clicking submit
                    if await self.captcha_solver.detect_captcha(page):
                        user_state(self.user_id).set_running(
                            action="Обнаружена CAPTCHA после отправки формы: решение...",
                            vacancy=vacancy.title,
                        )
                        logger.info("CAPTCHA appeared after submit click for #%s. Solving...", vacancy.hh_id)
                        solved = await self.captcha_solver.solve_captcha(page, application.id, session)
                        if not solved:
                            logger.warning("Failed to solve post-submit CAPTCHA for #%s", vacancy.hh_id)
                            break
                        await random_pause(min_s=1.5, max_s=2.5)

                    is_successful = await self._is_response_successful(page, vacancy.hh_id)
                else:
                    # No submit button left on page, re-check success status
                    is_successful = await self._is_response_successful(page, vacancy.hh_id)
                    break

            if not is_successful:
                # Check if captcha or unanswered questions blocked it
                has_captcha = await self.captcha_solver.detect_captcha(page)
                reason = "Blocked by CAPTCHA" if has_captcha else "Response not accepted (questions or external form)"
                logger.error(
                    "✗ Application NOT completed for vacancy #%s: %s. Marking as manual.",
                    vacancy.hh_id,
                    reason,
                )
                await self.browser_manager.capture_screenshot(
                    name_prefix=f"not_applied_{vacancy.hh_id}"
                )
                await update_application_status(
                    session, application.id, ApplicationStatus.manual
                )
                await update_vacancy_status(session, vacancy.id, VacancyStatus.manual)
                await session.commit()
                return False

            # Retry cover letter attachment if response only succeeded during Step 10
            if cover_letter and not letter_attached:
                letter_attached = await self._try_attach_cover_letter(
                    page=page,
                    cover_letter=cover_letter,
                    vacancy=vacancy,
                    application=application,
                    session=session,
                    has_questions=False,
                    max_polls=8,
                )

            if cover_letter and not letter_attached:
                logger.warning(
                    "Vacancy #%s: Cover letter was generated but could NOT be attached on hh.ru! Updating application record.",
                    vacancy.hh_id,
                )
                await session.execute(
                    update(Application)
                    .where(Application.id == application.id)
                    .values(cover_letter=f"[НЕ ПРИКРЕПЛЕНО К HH.RU]\n\n{cover_letter}")
                )
                await session.commit()

            # 10. Application successfully submitted and verified!
            now = datetime.now(timezone.utc)
            await update_application_status(
                session, application.id, ApplicationStatus.sent, sent_at=now
            )
            await update_vacancy_status(session, vacancy.id, VacancyStatus.applied)
            await upsert_daily_stats(session, user_id=vacancy.user_id, applications_delta=1)
            await session.commit()

            user_state(self.user_id).record_application_sent()
            user_state(self.user_id).event(f"Отклик отправлен, вакансия {vacancy.hh_id}")
            logger.info("✓ Successfully applied to vacancy #%s (%s)", vacancy.hh_id, vacancy.title)

            # 12. Crucial constraint: enforce randomized delay between applications (at least 15s)
            min_delay_raw = await get_setting(session, self.user_id, "min_delay_between_applies_sec")
            max_delay_raw = await get_setting(session, self.user_id, "max_delay_between_applies_sec")
            min_delay_val = int(min_delay_raw) if min_delay_raw is not None else None
            max_delay_val = int(max_delay_raw) if max_delay_raw is not None else None

            user_state(self.user_id).set_running(
                action=f"Пауза безопасности между откликами (мин. {max(15, min_delay_val or 15)} сек)..."
            )
            delay = await delay_between_applies(
                stop_event=stop_event,
                min_delay_sec=min_delay_val,
                max_delay_sec=max_delay_val,
            )
            logger.info("Safety cooldown delay completed: %.1f seconds", delay)
            return True

        except Exception as exc:
            logger.error("Error while processing vacancy #%s: %s", vacancy.hh_id, exc, exc_info=True)
            err_str = str(exc).lower()
            if "crash" in err_str or "target" in err_str or "closed" in err_str:
                logger.warning("Browser target crash/close detected. Resetting browser context...")
                try:
                    await self.browser_manager.restart()
                except Exception as r_err:
                    logger.error("Failed to restart browser manager after crash: %s", r_err)
            else:
                try:
                    await self.browser_manager.capture_screenshot(
                        name_prefix=f"error_{vacancy.hh_id}"
                    )
                except Exception:
                    pass
            await update_vacancy_status(session, vacancy.id, VacancyStatus.manual)
            await session.commit()
            return False
        finally:
            await self.browser_manager.cleanup_extra_tabs()

    async def _find_cover_letter_textarea(self, page: Page, has_questions: bool = False):
        """Find visible cover letter textarea without accidentally matching employer test question textareas."""
        form_cfg = self.selectors.get("apply_form", {})
        textarea_sel = form_cfg.get(
            "cover_letter_textarea",
            "textarea[data-qa='vacancy-response-popup-form-letter-input'], [data-qa='vacancy-response-letter-text'], [data-qa='vacancy-response-popup-form-letter-input'] textarea, textarea[name='letter'], textarea[placeholder*='сопроводит'], [data-qa*='letter'] textarea, textarea[aria-label*='сопроводит']",
        )
        # Strip overly generic fallback selectors if present in selectors.yaml
        specific_parts = [
            s.strip()
            for s in textarea_sel.split(",")
            if s.strip() and s.strip() not in ("textarea", "[data-qa*='magritte-textarea']")
        ]
        for sel in specific_parts:
            try:
                els = await page.query_selector_all(sel)
                for el in els:
                    if await el.is_visible():
                        return el
            except Exception:
                continue

        # Fallback: inspect all visible textareas and pick only one clearly intended for cover letter
        try:
            all_tas = await page.query_selector_all("textarea")
            for ta in all_tas:
                if not await ta.is_visible():
                    continue
                dqa = (await ta.get_attribute("data-qa") or "").lower()
                name = (await ta.get_attribute("name") or "").lower()
                ph = (await ta.get_attribute("placeholder") or "").lower()
                aria = (await ta.get_attribute("aria-label") or "").lower()
                meta = f"{dqa} {name} {ph} {aria}"
                if "letter" in meta or "сопроводит" in meta or "письм" in meta:
                    return ta
        except Exception:
            pass

        # Last resort only when there are NO employer questions on the page
        if not has_questions:
            try:
                ta = await page.query_selector("[data-qa*='bottom-sheet'] textarea, [class*='bottom-sheet'] textarea, [data-qa*='popup'] textarea")
                if ta and await ta.is_visible():
                    return ta
            except Exception:
                pass
        return None

    async def _try_attach_cover_letter(
        self,
        page: Page,
        cover_letter: str,
        vacancy: Vacancy,
        application: Application,
        session: AsyncSession,
        has_questions: bool = False,
        max_polls: int = 16,
    ) -> bool:
        """Poll for cover letter input or toggle button, enter text, and submit."""
        form_cfg = self.selectors.get("apply_form", {})
        toggle_sel = form_cfg.get(
            "cover_letter_toggle",
            "[data-qa='responded-success-attach-cover-letter'], [data-qa='vacancy-response-letter-toggle'], [data-qa='vacancy-response-popup-letter'], [data-qa*='cover-letter'], [data-qa*='letter-toggle'], [data-qa*='add-letter'], button:has-text('сопроводительное'), a:has-text('сопроводительное'), button:has-text('письмо'), a:has-text('письмо')",
        )

        user_state(self.user_id).set_running(
            action="Прикрепление сопроводительного письма", vacancy=vacancy.title
        )
        letter_input = None

        for _ in range(max_polls):
            letter_input = await self._find_cover_letter_textarea(page, has_questions=has_questions)
            if letter_input:
                break

            try:
                toggle_btns = await page.query_selector_all(toggle_sel)
                for toggle_btn in toggle_btns:
                    if await toggle_btn.is_visible():
                        logger.info("Found cover letter toggle button, opening input...")
                        try:
                            await toggle_btn.scroll_into_view_if_needed()
                        except Exception:
                            pass
                        await human_click(page, toggle_btn)
                        await random_pause(min_s=0.8, max_s=1.5)
                        letter_input = await self._find_cover_letter_textarea(page, has_questions=has_questions)
                        if letter_input:
                            break
            except Exception:
                pass

            if letter_input:
                break
            await asyncio.sleep(0.7)

        if not letter_input:
            logger.warning("Cover letter input not found for vacancy #%s.", vacancy.hh_id)
            return False

        try:
            await letter_input.scroll_into_view_if_needed()
        except Exception:
            pass

        logger.info("Entering cover letter into textarea...")
        await human_typing(page, letter_input, cover_letter)
        await random_pause(min_s=0.8, max_s=1.5)

        try:
            cur_val = await letter_input.input_value()
            if not cur_val or len(cur_val.strip()) < 10:
                logger.info("Textarea value short/empty after typing, applying fill()...")
                await letter_input.fill(cover_letter)
            await letter_input.dispatch_event("input")
            await letter_input.dispatch_event("change")
        except Exception as ev_err:
            logger.debug("Failed to dispatch input/change events: %s", ev_err)

        submit_candidates = [
            "[data-qa='vacancy-response-letter-submit']",
            "[data-qa='vacancy-response-submit-popup']",
            "[data-qa='vacancy-response-submit']",
            "[data-qa*='letter-submit']",
            "[data-qa*='bottom-sheet'] button:has-text('Прикрепить')",
            "[data-qa*='bottom-sheet'] button:has-text('Отправить')",
            "[data-qa*='bottom-sheet'] button:has-text('Сохранить')",
            "[data-qa*='bottom-sheet'] button:has-text('Откликнуться')",
            "[class*='bottom-sheet'] button:has-text('Прикрепить')",
            "[class*='bottom-sheet'] button:has-text('Отправить')",
            "[class*='bottom-sheet'] button:has-text('Сохранить')",
            "[class*='bottom-sheet'] button:has-text('Откликнуться')",
            "[data-qa*='popup'] button:has-text('Прикрепить')",
            "[data-qa*='popup'] button:has-text('Отправить')",
            "button:has-text('Прикрепить к отклику')",
            "button:has-text('Прикрепить')",
            "button:has-text('Сохранить')",
            "button:has-text('Отправить письмо')",
            "button:has-text('Отправить отклик')",
            "button:has-text('Отправить')",
            "button:has-text('Откликнуться')",
            "button[type='submit']",
        ]

        submit_btn = None
        for cand_sel in submit_candidates:
            try:
                btn = await page.query_selector(cand_sel)
                if btn and await btn.is_visible():
                    submit_btn = btn
                    break
            except Exception:
                continue

        if not submit_btn:
            logger.warning("Cover letter submit button not visible for #%s", vacancy.hh_id)
            return False

        try:
            await submit_btn.scroll_into_view_if_needed()
        except Exception:
            pass
        await human_click(page, submit_btn)
        await random_pause(min_s=1.5, max_s=3.0)
        logger.info("✓ Cover letter submitted successfully for #%s", vacancy.hh_id)

        if await self.captcha_solver.detect_captcha(page):
            user_state(self.user_id).set_running(
                action="Обнаружена CAPTCHA после отправки письма: решение...",
                vacancy=vacancy.title,
            )
            logger.info("CAPTCHA appeared after cover letter submission for #%s. Solving...", vacancy.hh_id)
            solved = await self.captcha_solver.solve_captcha(page, application.id, session)
            if solved:
                logger.info("✓ CAPTCHA resolved after cover letter submission for #%s", vacancy.hh_id)
            else:
                logger.warning("Failed to solve CAPTCHA after cover letter submission for #%s", vacancy.hh_id)
            await random_pause(min_s=1.5, max_s=2.5)

        return True
