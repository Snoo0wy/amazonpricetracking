import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup
from curl_cffi import requests

BASE_DIR = Path(__file__).resolve().parent.parent
PRODUCTS_PATH = BASE_DIR / "data" / "products.json"
HISTORY_PATH = BASE_DIR / "data" / "history.json"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TAX_RATE = float(os.getenv("TAX_RATE", "0.18"))


def load_json(path: Path, default):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[알림 건너뜀] TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID가 설정되지 않았습니다.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code != 200:
            print(f"[텔레그램 오류] {resp.status_code}: {resp.text}")
    except Exception as e:
        print(f"[텔레그램 예외] {e}")


def parse_price(text: str):
    if not text:
        return None
    cleaned = re.sub(r"[^0-9.]", "", text)
    try:
        return float(cleaned)
    except ValueError:
        return None


def fetch_amazon_product(url: str):
    headers = {
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.amazon.com/",
    }
    resp = requests.get(
        url,
        headers=headers,
        impersonate="chrome124",
        timeout=20,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    html = resp.text
    if "Enter the characters you see below" in html or "captcha" in html.lower():
        raise RuntimeError("캡차(봇 차단) 페이지가 반환되었습니다.")

    soup = BeautifulSoup(html, "html.parser")

    price = None
    selectors = [
        "span.a-price.aok-align-center span.a-offscreen",
        "div#corePriceDisplay_desktop_feature_div span.a-offscreen",
        "div#corePrice_feature_div span.a-offscreen",
        "span#priceblock_ourprice",
        "span#priceblock_dealprice",
        "span.a-price span.a-offscreen",
    ]
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            candidate = parse_price(el.get_text(strip=True))
            if candidate and candidate > 0:
                price = candidate
                break

    availability_el = soup.select_one("#availability")
    availability_text = availability_el.get_text(" ", strip=True).lower() if availability_el else ""
    in_stock = True
    if "currently unavailable" in availability_text or "out of stock" in availability_text:
        in_stock = False

    title_el = soup.select_one("#productTitle")
    title = title_el.get_text(strip=True) if title_el else None

    img_el = soup.select_one("#landingImage")
    image_url = img_el.get("src") if img_el else None

    return {
        "price_usd": price,
        "in_stock": in_stock,
        "title": title,
        "image_url": image_url,
    }


def calculate_landed_cost(price_usd: float, shipping_usd: float, include_tax: bool):
    duty_tax_usd = 0.0
    if include_tax and price_usd > 200.0:
        duty_tax_usd = round((price_usd + shipping_usd) * TAX_RATE, 2)
    total_usd = round(price_usd + shipping_usd + duty_tax_usd, 2)
    return duty_tax_usd, total_usd


def main():
    products = load_json(PRODUCTS_PATH, [])
    history = load_json(HISTORY_PATH, {})

    if not products:
        print("추적할 상품이 없습니다. data/products.json을 확인하세요.")
        return

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    products_updated = False
    history_updated = False

    for product in products:
        asin = product.get("asin")
        url = product.get("url") or f"https://www.amazon.com/dp/{asin}"
        shipping_fee = float(product.get("shipping_fee_usd", 0.0))
        include_tax = bool(product.get("include_tax", True))
        target_price = float(product.get("target_price_usd", 0.0))
        last_notified = product.get("last_notified_price")

        print(f"수집 중: {asin} ({product.get('title', '')})")
        try:
            info = fetch_amazon_product(url)
            price = info["price_usd"]
            if price is None:
                print("  -> 가격 정보를 찾지 못했습니다. (품절 또는 페이지 구조 변경)")
                continue

            if not product.get("title") and info["title"]:
                product["title"] = info["title"]
                products_updated = True
            if not product.get("image_url") and info["image_url"]:
                product["image_url"] = info["image_url"]
                products_updated = True

            duty_tax, total_usd = calculate_landed_cost(price, shipping_fee, include_tax)
            entry = {
                "timestamp": now_iso,
                "price_usd": price,
                "shipping_usd": shipping_fee,
                "duty_tax_usd": duty_tax,
                "total_usd": total_usd,
                "in_stock": info["in_stock"],
            }

            history.setdefault(asin, []).append(entry)
            history[asin] = history[asin][-180:]
            history_updated = True

            print(f"  -> 성공: 상품가 ${price:.2f} / 실구매가 ${total_usd:.2f} / 재고: {info['in_stock']}")

            if target_price > 0 and price <= target_price and info["in_stock"]:
                if last_notified is None or price < float(last_notified):
                    msg = (
                        f"🚨 <b>아마존 목표가 도달!</b>\n\n"
                        f"<b>{product.get('title', asin)}</b>\n"
                        f"• 현재가: <b>${price:.2f}</b> (목표가: ${target_price:.2f})\n"
                        f"• 예상 실구매가(배송/관부가세 포함): <b>${total_usd:.2f}</b>\n"
                        f"• <a href='{url}'>아마존에서 바로 보기</a>"
                    )
                    send_telegram(msg)
                    product["last_notified_price"] = price
                    products_updated = True
                    print("  -> 텔레그램 알림 발송 완료")

        except Exception as e:
            print(f"  -> 실패 ({asin}): {e}")

        time.sleep(3)

    if history_updated:
        save_json(HISTORY_PATH, history)
    if products_updated:
        save_json(PRODUCTS_PATH, products)


if __name__ == "__main__":
    main()
