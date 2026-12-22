"""Scraper for Chilli & Lime restaurant."""

from datetime import date, datetime
from typing import Optional, List, Tuple
import json
import re
import requests
from bs4 import BeautifulSoup
from luncher.scrapers.base import BaseScraper
from luncher.scrapers.registry import ScraperRegistry
from luncher.core.models import DailyMenu, MenuItem, MenuItemType


@ScraperRegistry.register('chilli_lime')
class ChilliLimeScraper(BaseScraper):
    """Scraper for Chilli & Lime restaurant (https://chilliandlime.choiceqr.com/online-menu).

    Structure: Next.js page with JSON in <script id="__NEXT_DATA__">.
    The site may render a loading skeleton with no actual menu data in __NEXT_DATA__,
    so we fall back to parsing the rendered HTML directly.

    HTML structure (rendered):
      div#section-<id>  — section container, has sectionTitle with 'POLEDNÍ MENU'
        div.styles_menuItem__Ne9qh  — individual menu item
          div.styles_menuItemTitle__1Xk7q  — item name
          div.styles_menuItemPrice__2JDIW  — price text, e.g. "149 Kč"
          div.styles_menuItemDescription__XyAx_  — description (first one with text)
    """

    async def scrape(self, target_date: Optional[date] = None) -> DailyMenu:
        if target_date is None:
            target_date = date.today()

        try:
            response = requests.get(self.config.url, timeout=30)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'lxml')

            # First attempt: parse from __NEXT_DATA__ JSON
            items, raw_text = self._try_next_data(soup)

            # Second attempt: parse from rendered HTML
            if not items:
                items, raw_text = self._try_html_parse(soup)

            if not items:
                return self.create_error_menu(target_date, "Nepodařilo se najít položky poledního menu")

            return DailyMenu(
                restaurant_id=self.config.id,
                restaurant_name=self.config.name,
                date=target_date,
                items=items,
                raw_text=raw_text,
                scraped_at=datetime.now(),
                url=self.config.url
            )

        except requests.RequestException as e:
            return self.create_error_menu(target_date, f"Chyba načítání: {e}")
        except Exception as e:
            return self.create_error_menu(target_date, f"Chyba scrapování: {e}")

    # ------------------------------------------------------------------
    # Strategy 1: __NEXT_DATA__ JSON (original approach, kept as primary)
    # ------------------------------------------------------------------

    def _try_next_data(self, soup: BeautifulSoup) -> Tuple[List[MenuItem], str]:
        script = soup.find('script', id='__NEXT_DATA__')
        if not script or not script.string:
            return [], ""

        try:
            data = json.loads(script.string)
        except json.JSONDecodeError:
            return [], ""

        # Walk the whole JSON tree looking for 'categories' and 'menu' keys,
        # because the nesting path may have changed (was props.app, may differ now).
        app = self._find_app_node(data)
        if not app:
            return [], ""

        cat_id = self._find_lunch_category_id(app)
        if not cat_id:
            return [], ""

        items, raw_text = self._extract_items_from_json(app, cat_id)
        return items, raw_text

    def _find_app_node(self, data: dict) -> Optional[dict]:
        """
        Recursively search for a dict node that contains both 'categories' and 'menu'
        lists, which is the characteristic shape of the app data object.
        """
        if isinstance(data, dict):
            if 'categories' in data and 'menu' in data:
                if isinstance(data['categories'], list) and isinstance(data['menu'], list):
                    return data
            for value in data.values():
                result = self._find_app_node(value)
                if result is not None:
                    return result
        elif isinstance(data, list):
            for item in data:
                result = self._find_app_node(item)
                if result is not None:
                    return result
        return None

    def _find_lunch_category_id(self, app: dict) -> Optional[str]:
        """Find the lunch menu category ID."""
        for cat in app.get('categories', []):
            hurl = cat.get('hurl', '').lower()
            name = cat.get('name', '').upper()
            if (
                'poledni' in hurl
                or 'obed' in hurl
                or 'POLEDNÍ' in name
                or 'POLEDNI' in name.upper()
                or 'POLEDNÍ MENU' in name
            ):
                return cat.get('_id') or cat.get('id')
        cats = app.get('categories', [])
        if cats:
            return cats[0].get('_id') or cats[0].get('id')
        return None

    def _extract_items_from_json(self, app: dict, cat_id: str) -> Tuple[List[MenuItem], str]:
        """Extract items belonging to the lunch category."""
        items = []
        raw_parts = []

        for item in app.get('menu', []):
            item_cat = item.get('category') or item.get('categoryId') or item.get('category_id')
            if item_cat != cat_id:
                continue

            name = (item.get('name') or '').strip()
            description = (item.get('description') or '').strip()

            # Price stored in halíře (1/100 Kč)
            price_raw = item.get('price', 0)
            price = float(price_raw) / 100 if price_raw else None

            if not name:
                continue

            raw_parts.append(
                f"{name}{' - ' + description if description else ''}"
                f"{' - ' + str(price) + ' Kč' if price else ''}"
            )

            item_type = self._classify_item(name)

            # For the generic soup label, use description as the name
            if item_type == MenuItemType.SOUP and description and 'polední' in name.lower():
                name = description
                description = ''

            items.append(MenuItem(
                name=name,
                description=description or None,
                price=price,
                type=item_type
            ))

        return items, "\n".join(raw_parts)

    # ------------------------------------------------------------------
    # Strategy 2: Parse rendered HTML directly
    # ------------------------------------------------------------------

    def _try_html_parse(self, soup: BeautifulSoup) -> Tuple[List[MenuItem], str]:
        """
        Parse the rendered HTML for the lunch section.

        The lunch section is a div whose id starts with 'section-' and whose
        sectionTitle element contains 'POLEDNÍ'.  Within it, each menu item is a
        div with class containing 'menuItem__' (but NOT 'menuCategory' or loading
        skeleton classes).
        """
        lunch_section = self._find_lunch_section(soup)
        if not lunch_section:
            return [], ""

        items = []
        raw_parts = []

        # Find all menu item containers inside the section
        item_divs = lunch_section.find_all('div', class_=re.compile(r'styles_menuItem__'))
        for item_div in item_divs:
            # Skip loading skeleton placeholders (they have no real text)
            title_el = item_div.find(class_=re.compile(r'styles_menuItemTitle__'))
            price_el = item_div.find(class_=re.compile(r'styles_menuItemPrice__'))

            name = title_el.get_text(strip=True) if title_el else ''
            if not name:
                continue

            # Price: strip non-numeric chars except decimal separator
            price = None
            if price_el:
                price_text = price_el.get_text(strip=True)
                price = self._parse_price(price_text)

            # Description: first description block that has meaningful text
            description = ''
            desc_els = item_div.find_all(class_=re.compile(r'styles_menuItemDescription__'))
            for desc_el in desc_els:
                text = desc_el.get_text(separator=' ', strip=True)
                # Skip blocks that only contain allergen icons / empty skeleton text
                if text and len(text) > 2 and not re.match(r'^[\d\s,]+$', text):
                    description = text
                    break

            raw_parts.append(
                f"{name}{' - ' + description if description else ''}"
                f"{' - ' + str(price) + ' Kč' if price else ''}"
            )

            item_type = self._classify_item(name)

            if item_type == MenuItemType.SOUP and description and 'polední' in name.lower():
                name = description
                description = ''

            items.append(MenuItem(
                name=name,
                description=description or None,
                price=price,
                type=item_type
            ))

        return items, "\n".join(raw_parts)

    def _find_lunch_section(self, soup: BeautifulSoup) -> Optional[BeautifulSoup]:
        """Return the div that represents the POLEDNÍ MENU section."""
        # Sections have id="section-<objectid>"
        for section in soup.find_all('div', id=re.compile(r'^section-')):
            title_el = section.find(class_=re.compile(r'sectionTitle|DefaultView_sectionTitle'))
            if title_el:
                title_text = title_el.get_text(strip=True).upper()
                if 'POLEDNÍ' in title_text or 'POLEDNI' in title_text:
                    return section
        # Fallback: search by sectionTitle text anywhere on the page
        for title_el in soup.find_all(class_=re.compile(r'sectionTitle')):
            title_text = title_el.get_text(strip=True).upper()
            if 'POLEDNÍ' in title_text or 'POLEDNI' in title_text:
                # Walk up to the section container
                parent = title_el.parent
                while parent and parent.name != 'div':
                    parent = parent.parent
                # Go up a couple more levels to encompass items
                for _ in range(5):
                    if parent and parent.find_all('div', class_=re.compile(r'styles_menuItem__')):
                        return parent
                    if parent:
                        parent = parent.parent
        return None

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_price(price_text: str) -> Optional[float]:
        """Extract a float price from a string like '149 Kč' or '149,00'."""
        match = re.search(r'(\d[\d\s]*[,.]?\d*)', price_text.replace('\xa0', ' '))
        if match:
            raw = match.group(1).replace(' ', '').replace(',', '.')
            try:
                return float(raw)
            except ValueError:
                pass
        return None

    @staticmethod
    def _classify_item(name: str) -> MenuItemType:
        nl = name.lower()
        if any(w in nl for w in ['polévka', 'soup', 'vývar', 'polévkový']):
            return MenuItemType.SOUP
        if any(w in nl for w in ['dezert', 'dessert', 'dort', 'palačink']):
            return MenuItemType.DESSERT
        return MenuItemType.MAIN