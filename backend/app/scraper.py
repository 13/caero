"""Price scraper using Patchright."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass

from patchright.async_api import Browser, Page

from app.config import settings
from app.parsing import detect_currency, parse_price

logger = logging.getLogger(__name__)

_scrape_sem = asyncio.Semaphore(settings.scraper_concurrency)


@dataclass
class ScrapeResult:
    price: float | None
    currency: str | None
    final_url: str | None
    # Why no price was found (a FAILURE_* code), None on success. Shown to the
    # user so "check failed" can say whether to fix the selector or wait it out.
    error: str | None = None
    # Which strategy produced the price: selector | ld_json | itemprop | data_price.
    # A product that only works via a fallback has a silently broken selector.
    source: str | None = None
    # For FAILURE_PAGE_ERROR, the exception text — kept in the admin event log.
    error_detail: str | None = None


FAILURE_TIMEOUT = "timeout"          # whole scrape exceeded SCRAPE_TIMEOUT_SECONDS
FAILURE_PAGE_ERROR = "page_error"    # navigation/browser error (blocked, DNS, crash)
FAILURE_UNAVAILABLE = "unavailable"  # page says the product is unavailable
FAILURE_NO_MATCH = "no_match"        # selector matched nothing, no fallback price
FAILURE_UNPARSEABLE = "unparseable"  # selector matched, text wasn't a price


async def _is_unavailable(page: Page) -> bool:
    """Detect an explicit "product unavailable" state (Amazon-style pages).

    Returns True only on a positive unavailability signal and no active buy box,
    so it stays a no-op for sites that don't render these markers and for
    in-stock products. Two signals count:

    - the availability box says the product is unavailable;
    - "no featured offer": the buy box only offers "See all buying options",
      with no add-to-cart button and no core price block. The page then has no
      price of its own, and the fallbacks would pick up a recommendation
      carousel's price (another product's ``data-price``).
    - only used offers: the buy box lists used offers and no new one. Amazon
      renders the core price block inside the used row, so the selector would
      record a used price as the product's price.
    """
    try:
        if await _has_no_featured_offer(page):
            return True
        if await page.evaluate(_ONLY_USED_OFFERS_JS) is True:
            return True
        avail = await page.query_selector("#availability")
        if avail is None:
            return False
        text = (await avail.inner_text() or "").strip().lower()
        markers = (
            "non disponibile",        # IT — "Attualmente non disponibile"
            "currently unavailable",  # EN
            "nicht verfügbar",        # DE
            "no disponible",          # ES
            "non disponible",         # FR
        )
        if not any(marker in text for marker in markers):
            return False
        # Confirm there's no purchasable buy box, to avoid false positives where
        # the unavailable text refers to one shipping option but the item sells.
        return await page.query_selector(_AMAZON_BUY_BUTTONS) is None
    except Exception:
        return False


_AMAZON_BUY_BUTTONS = (
    "#add-to-cart-button, #buy-now-button, #addToCart_feature_div input[name='submit.add-to-cart']"
)
_AMAZON_CORE_PRICE = "#corePrice_feature_div, #corePriceDisplay_desktop_feature_div"


# A used-offer row (#usedAccordionRow in the buy box, #apex_desktop_usedAccordionRow
# in the center column) with no buy button and no core price block outside the
# used rows: there is no new offer, only used ones.
_ONLY_USED_OFFERS_JS = (
    """() => {
  const used = '[id$="usedAccordionRow"]';
  if (!document.querySelector('#usedAccordionRow')) return false;
  const outsideUsed = sel =>
    Array.from(document.querySelectorAll(sel)).some(el => !el.closest(used));
  return !outsideUsed(BUY_BUTTONS) && !outsideUsed(CORE_PRICE);
}"""
    .replace("BUY_BUTTONS", repr(_AMAZON_BUY_BUTTONS))
    .replace("CORE_PRICE", repr(_AMAZON_CORE_PRICE))
)


async def _has_no_featured_offer(page: Page) -> bool:
    # Positive marker first: a missing buy button alone could just mean the buy
    # box hasn't rendered yet.
    if await page.query_selector("#buybox-see-all-buying-choices") is None:
        return False
    if await page.query_selector(_AMAZON_BUY_BUTTONS) is not None:
        return False
    return await page.query_selector(_AMAZON_CORE_PRICE) is None


async def _try_ld_json(page: Page) -> tuple[float | None, str | None]:
    try:
        scripts = await page.query_selector_all("script[type='application/ld+json']")
        for script in scripts:
            text = await script.inner_text()
            data = json.loads(text)
            # Handle @graph array
            if isinstance(data, dict) and "@graph" in data:
                data = data["@graph"]
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and "offers" in item:
                        data = item
                        break
            if isinstance(data, dict):
                offers = data.get("offers")
                if isinstance(offers, list) and offers:
                    offers = offers[0]
                if isinstance(offers, dict):
                    price = offers.get("price")
                    if price is not None:
                        currency = offers.get("priceCurrency")
                        return float(price), currency if isinstance(currency, str) else None
    except Exception:
        pass
    return None, None


async def _try_itemprop(page: Page) -> tuple[float | None, str | None]:
    try:
        el = await page.query_selector("[itemprop='price']")
        if el:
            currency = None
            currency_el = await page.query_selector("[itemprop='priceCurrency']")
            if currency_el:
                currency = await currency_el.get_attribute("content")

            content = await el.get_attribute("content")
            if content:
                return parse_price(content), currency
            text = await el.inner_text()
            return parse_price(text), currency or detect_currency(text)
    except Exception:
        pass
    return None, None


# data-price attributes not inside another product's block: carousels and
# recommendation lists, or (Amazon) a [data-asin] block for a different ASIN
# than the one in the page URL.
_DATA_PRICE_JS = """() => {
  const foreign = '.a-carousel, .a-carousel-card, [class*="carousel" i], [id*="carousel" i],'
    + ' [class*="recommend" i], [id*="recommend" i]';
  const href = window.location.href;
  return Array.from(document.querySelectorAll('[data-price]'))
    .filter(el => !el.closest(foreign))
    .filter(el => {
      const owner = el.closest('[data-asin]');
      const asin = owner && owner.getAttribute('data-asin');
      return !asin || href.includes(asin);
    })
    .map(el => el.getAttribute('data-price'));
}"""


async def _try_data_price(page: Page) -> float | None:
    """Last-resort fallback: a page-wide ``data-price`` attribute.

    Product pages also carry data-price on recommendation cards for *other*
    products, so those are skipped, and the result is only trusted when every
    remaining value agrees. Otherwise no price beats someone else's price.
    """
    try:
        values = await page.evaluate(_DATA_PRICE_JS)
    except Exception:
        return None
    prices = {p for v in values or [] if v and (p := parse_price(v)) is not None}
    return prices.pop() if len(prices) == 1 else None


async def scrape_price(
    browser: Browser, url: str, selector: str, price_format: str = "auto"
) -> ScrapeResult:
    """
    Scrape a price from the given URL using the given CSS selector.
    Falls back to ld+json, itemprop, and data-price if selector fails.
    """
    async with _scrape_sem:
        # page.goto has its own timeout, but every other await here (context
        # creation, selector waits, the closes) has none. A wedged browser would
        # hold this concurrency slot forever and, with enough of them, stop all
        # scraping without a single error line.
        timeout = settings.scrape_timeout_seconds or None
        try:
            async with asyncio.timeout(timeout):
                return await _scrape_price(browser, url, selector, price_format)
        except TimeoutError:
            logger.warning("scrape_price timed out after %ss for %s", timeout, url)
            return ScrapeResult(None, None, None, FAILURE_TIMEOUT)


async def _scrape_price(
    browser: Browser, url: str, selector: str, price_format: str = "auto"
) -> ScrapeResult:
    context = None
    page = None
    try:
        # Realistic context; deliberately no user_agent override — Patchright's
        # own UA matches the bundled Chromium, a stale hardcoded one is a
        # fingerprinting red flag. Locale/timezone must agree with each other,
        # so both come from config.
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale=settings.scraper_locale,
            timezone_id=settings.scraper_timezone,
            has_touch=False,
            is_mobile=False,
        )
        page = await context.new_page()

        await page.goto(url, timeout=60000, wait_until="domcontentloaded")
        await page.wait_for_timeout(500)

        # If the page explicitly reports the product as unavailable, return no
        # price up front — don't let the selector or fallbacks pick up a stale or
        # unrelated price elsewhere on the page.
        if await _is_unavailable(page):
            logger.info("Product page reports unavailable, returning no price: %s", url)
            return ScrapeResult(None, None, await _current_url(page), FAILURE_UNAVAILABLE)

        price = None
        currency = None
        source = None
        selector_matched = False

        # Primary: user-supplied CSS selector
        try:
            await page.wait_for_selector(selector, timeout=10000)
            el = page.locator(selector).first
            if await el.count() > 0:
                selector_matched = True
                text = await el.inner_text()
                price = parse_price(text, price_format)
                currency = detect_currency(text)
                if price is not None:
                    source = "selector"
        except Exception:
            pass

        # Fallback 1: ld+json
        if price is None:
            price, currency = await _try_ld_json(page)
            if price is not None:
                source = "ld_json"

        # Fallback 2: itemprop="price"
        if price is None:
            price, currency = await _try_itemprop(page)
            if price is not None:
                source = "itemprop"

        # Fallback 3: data-price attribute
        if price is None:
            price = await _try_data_price(page)
            currency = None
            if price is not None:
                source = "data_price"

        error = None
        if price is None:
            error = FAILURE_UNPARSEABLE if selector_matched else FAILURE_NO_MATCH
        return ScrapeResult(price, currency, await _current_url(page), error, source=source)

    except Exception as exc:
        logger.warning("scrape_price failed for %s: %s", url, exc)
        return ScrapeResult(None, None, None, FAILURE_PAGE_ERROR, error_detail=str(exc)[:300])
    finally:
        # Bounded: this cleanup also runs when the outer timeout fires, and a
        # browser wedged enough to trip that can wedge its own teardown too.
        await _close_quietly(page)
        await _close_quietly(context)


async def _close_quietly(target: object | None, timeout: float = 10.0) -> None:
    if target is None:
        return
    try:
        async with asyncio.timeout(timeout):
            await target.close()
    except (Exception, asyncio.CancelledError):
        pass


async def _current_url(page: Page) -> str | None:
    # Capture URL after all scraping so JS-based redirects (including pushState)
    # are reflected. page.url is a cached Python-side property; evaluate forces
    # a browser round-trip.
    try:
        return await page.evaluate("window.location.href")
    except Exception:
        return page.url
