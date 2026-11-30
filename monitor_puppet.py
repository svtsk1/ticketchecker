import html
import json
import os
import re
import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

# Сайт периодически переключается между двумя версиями афиши,
# поэтому проверяем обе страницы.
OLD_URL = "https://puppet-minsk.by/afisha"          # строки «3 Января, Вс» / «11:00» / название
NEW_URL = "https://puppet-minsk.by/bilety/afisha"   # таблица «03.01.2027 11:00 | название»
NEW_MONTH_ID = "item_mounth-2027-01"                # id блока января на новой странице
MONTH_NUM = "01"                                    # январь
OLD_MONTH_NAME = "января"

STATE_FILE = "seen_january.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

IGNORE_TITLES = {
    # "Волшебное путешествие",
    # "За снежной королевой",
    # "Умная собачка Соня",
    # "Морозко",
}

OLD_DATE_RE = re.compile(r"^(\d{1,2})\s+([А-Яа-яЁё]+),\s+[А-Яа-яЁё]{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")
NEW_DT_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}:\d{2})$")


class LayoutNotFound(Exception):
    """На странице нет афиши в ожидаемом формате."""


def make_id(day: int, time_str: str, title: str) -> str:
    # Единый ключ для обеих версий сайта: «03.01 | 11:00 | Название».
    return f"{day:02d}.{MONTH_NUM} | {time_str} | {title}"


def send_telegram(text: str):
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(api_url, json=payload, timeout=15)
    resp.raise_for_status()


def normalize_seen_id(item: str) -> str:
    """Переводит записи старых форматов в единый ключ."""
    parts = [p.strip() for p in item.split("|")]
    if len(parts) != 3:
        return item
    date_part, time_str, title = parts
    m = OLD_DATE_RE.match(date_part)          # «3 Января, Вс»
    if m:
        return make_id(int(m.group(1)), time_str, title)
    m = re.match(r"^(\d{2})\.(\d{2})\.\d{4}$", date_part)  # «03.01.2027»
    if m:
        return make_id(int(m.group(1)), time_str, title)
    return item


def load_seen() -> set:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return {normalize_seen_id(x) for x in json.load(f)}
    return set()


def save_seen(items: set):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(items), f, ensure_ascii=False, indent=2)


def fetch(url: str) -> BeautifulSoup:
    response = requests.get(url, headers=HEADERS, timeout=20)
    response.raise_for_status()
    # Сервер не указывает charset в Content-Type, и requests тогда считает
    # страницу ISO-8859-1 (кириллица превращается в «ÐÐ°...»). Отдаём байты:
    # BeautifulSoup сам возьмёт кодировку из <meta charset="utf-8">.
    return BeautifulSoup(response.content, "html.parser")


def parse_old_page(soup: BeautifulSoup) -> list[dict]:
    lines = [line.strip() for line in soup.get_text("\n").split("\n") if line.strip()]

    events = []
    found_any_month = False
    i = 0
    while i < len(lines) - 2:
        m = OLD_DATE_RE.match(lines[i])
        if m and TIME_RE.match(lines[i + 1]):
            found_any_month = True
            if m.group(2).lower() == OLD_MONTH_NAME:
                day, time_str, title = int(m.group(1)), lines[i + 1], lines[i + 2]
                events.append({
                    "id": make_id(day, time_str, title),
                    "date": lines[i],
                    "time": time_str,
                    "title": title,
                    "link": OLD_URL,
                })
            i += 3
        else:
            i += 1

    if not found_any_month:
        raise LayoutNotFound("на странице нет ни одного спектакля в старом формате")
    return events


def parse_new_page(soup: BeautifulSoup) -> list[dict]:
    if not soup.select(".afisha_listcontainer"):
        raise LayoutNotFound("на странице нет блоков афиши в новом формате")

    container = soup.find(id=NEW_MONTH_ID)
    if container is None:
        return []  # январь ещё не выложен

    events = []
    for row in container.select("tbody tr"):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        m = NEW_DT_RE.match(cells[0].get_text(strip=True))
        if not m:
            continue
        day, month, year, time_str = m.groups()
        title = cells[1].get_text(strip=True)
        link = cells[1].find("a")
        events.append({
            "id": make_id(int(day), time_str, title),
            "date": f"{day}.{month}.{year}",
            "time": time_str,
            "title": title,
            "link": link["href"] if link and link.has_attr("href") else NEW_URL,
        })
    return events


def parse_january_events() -> list[dict]:
    """Собирает январские спектакли с обеих версий афиши (без дублей)."""
    events: dict[str, dict] = {}
    layout_found = False
    errors = []

    # Новую страницу проверяем первой: у неё есть прямые ссылки на покупку.
    for name, url, parser in (
        ("новая", NEW_URL, parse_new_page),
        ("старая", OLD_URL, parse_old_page),
    ):
        try:
            page_events = parser(fetch(url))
        except LayoutNotFound as e:
            print(f"[{name}] {url}: {e}")
            continue
        except requests.RequestException as e:
            print(f"[{name}] {url}: не удалось загрузить: {e}")
            errors.append(e)
            continue

        layout_found = True
        print(f"[{name}] {url}: январских спектаклей найдено: {len(page_events)}")
        for ev in page_events:
            events.setdefault(ev["id"], ev)

    if not layout_found:
        if errors:
            raise RuntimeError("Не удалось проверить ни одну из страниц афиши (ошибки сети)")
        raise RuntimeError("Ни на одной странице не найдена афиша: вероятно, изменилась вёрстка сайта")

    return list(events.values())


def check_updates():
    seen = load_seen()
    events = parse_january_events()

    new_events = []
    for ev in events:
        if ev["id"] not in seen:
            seen.add(ev["id"])
            if ev["title"] not in IGNORE_TITLES:
                new_events.append(ev)

    save_seen(seen)

    if new_events:
        lines = ["🎭 <b>Новые спектакли на январь в Театре кукол!</b>\n"]
        for ev in new_events:
            link = html.escape(ev["link"], quote=True)
            title = html.escape(ev["title"])
            lines.append(f"• <a href='{link}'><b>{title}</b></a> — {ev['date']} в {ev['time']}")
        lines.append(f"\n🔗 <a href='{NEW_URL}'>Афиша</a> · <a href='{OLD_URL}'>старая афиша</a>")

        send_telegram("\n".join(lines))
        print(f"Отправлено уведомление о {len(new_events)} новых событиях.")
    else:
        print("Новых постановок на январь пока нет.")


if __name__ == "__main__":
    check_updates()
