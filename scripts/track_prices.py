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

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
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
        return False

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
            return False
        return True
    except Exception as e:
        print(f"[텔레그램 예외] {e}")
        return False


def parse_price(text: str):
    if not text:
        return None
    cleaned = re.sub(r"[^0-9.]", "", text)
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_asin(text):
    if not text:
        return None
    text = str(text).strip()
    if re.fullmatch(r"[A-Z0-9]{10}", text, re.IGNORECASE):
        return text.upper()
    patterns = [
        r"/(?:dp|gp/aw/d|gp/product|gp/offer-listing|product|exec/obidos/ASIN|o/ASIN)/([A-Z0-9]{10})(?:[/?#]|$)",
        r"[?&](?:asin|ASIN|pd_rd_i|creativeASIN)=([A-Z0-9]{10})(?:[&#]|$)",
        r"(?:ASIN|asin)\s*[:=]\s*([A-Z0-9]{10})\b",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return m.group(1).upper()
    return None


def extract_asin_from_html(html: str):
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.find("link", rel="canonical")
    if canonical and canonical.get("href"):
        asin = extract_asin(canonical["href"])
        if asin:
            return asin
    for selector in ("input#ASIN", "input[name='ASIN']", "[data-asin]"):
        el = soup.select_one(selector)
        if el:
            value = (el.get("value") or el.get("data-asin") or "").strip()
            if re.fullmatch(r"[A-Z0-9]{10}", value, re.IGNORECASE):
                return value.upper()
    return None


def resolve_short_link(url: str):
    # a.co/amzn.to/amzn.asia 단축링크는 브라우저 CORS 때문에 index.html에서
    # ASIN을 뽑을 수 없어 asin이 빈 채로 저장된다. 서버 쪽인 여기서
    # 리다이렉트를 따라가 ASIN을 채운다.
    resp = requests.get(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
        impersonate="chrome131",
        timeout=30,
        allow_redirects=True,
    )
    final_url = str(resp.url)
    asin = extract_asin(final_url) or extract_asin_from_html(resp.text)
    return asin, final_url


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
        "#apex_desktop .a-price .a-offscreen",
        ".priceToPay .a-offscreen",
        "#price_inside_buybox",
        "#newBuyBoxPrice",
        "#buyNewSection .a-price .a-offscreen",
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
    if price is None:
        m = re.search(r'"priceAmount"\s*:\s*([0-9]+(?:\.[0-9]+)?)', resp.text) or re.search(r'"displayPrice"\s*:\s*"\$([0-9,]+(?:\.[0-9]+)?)"', resp.text)
        if m:
            price = parse_price(m.group(1))
    in_stock = True
    if "currently unavailable" in availability_text or "out of stock" in availability_text:
        in_stock = False

    title_el = soup.select_one("#productTitle")
    title = title_el.get_text(strip=True) if title_el else None

    img_el = soup.select_one("#landingImage")
    image_url = None
    if img_el:
        image_url = img_el.get("data-old-hires") or img_el.get("src")
        if not image_url and img_el.get("data-a-dynamic-image"):
            try:
                image_url = next(iter(json.loads(img_el["data-a-dynamic-image"])))
            except Exception:
                pass
    if not image_url:
        og_image = soup.find("meta", attrs={"property": "og:image"})
        if og_image and og_image.get("content"):
            image_url = og_image["content"]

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
        asin = (product.get("asin") or "").strip().upper()
        pending_url = (product.get("url") or "").strip()
        if not asin:
            asin = extract_asin(pending_url) or ""
        if not asin and pending_url:
            # 단축링크(a.co/amzn.to/amzn.asia): 리다이렉트를 따라가 ASIN을 채운다.
            # 이후 가격 수집이 실패해도 채운 asin/url은 products.json에 저장된다.
            try:
                resolved_asin, final_url = resolve_short_link(pending_url)
            except Exception as e:
                resolved_asin, final_url = None, pending_url
                print(f"  -> 단축링크 해석 실패 {pending_url}: {e}")
            if resolved_asin:
                asin = resolved_asin
                print(f"  -> 단축링크 해석: {pending_url} -> ASIN {asin}")
        if asin:
            canonical_url = f"https://www.amazon.com/dp/{asin}"
            if product.get("asin") != asin or pending_url != canonical_url:
                product["asin"] = asin
                product["url"] = canonical_url
                products_updated = True
        else:
            print(f"  -> ASIN 확인 불가, 건너뜀: {pending_url}")
            continue
        url = product.get("url") or f"https://www.amazon.com/dp/{asin}"
        shipping_fee = float(product.get("shipping_usd", product.get("shipping_fee_usd", 0.0)) or 0.0)
        include_tax = bool(product.get("include_tax", True))
        target_price = float(product.get("target_price_usd", 0.0))
        last_notified = product.get("last_notified_price")

        print(f"수집 중: {asin} ({product.get('title', '')})")
        try:
            info = fetch_amazon_product(url)
            price = info["price_usd"]
            if price is None:
                if product.get("title") in (None, "", asin, "ASIN 확인 중") and info["title"]:
                    product["title"] = info["title"]
                    products_updated = True
                if not product.get("image_url") and info["image_url"]:
                    product["image_url"] = info["image_url"]
                    products_updated = True
                print(f"  -> 가격 정보를 찾지 못했습니다. (품절/구조 변경/차단 가능) title={info['title']!r} image={'있음' if info['image_url'] else '없음'}")
                continue

            if product.get("title") in (None, "", asin, "ASIN 확인 중") and info["title"]:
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
                    if send_telegram(msg):
                        product["last_notified_price"] = price
                        products_updated = True
                        print("  -> 텔레그램 알림 발송 완료")
                    else:
                        print("  -> Telegram alert failed; will retry next run")

        except Exception as e:
            print(f"  -> 실패 ({asin}): {e}")

        time.sleep(3)

    if history_updated:
        save_json(HISTORY_PATH, history)
    if products_updated:
        save_json(PRODUCTS_PATH, products)


if __name__ == "__main__":
    main()
