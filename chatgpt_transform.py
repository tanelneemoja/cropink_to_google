import csv
import html
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

import pandas as pd
import requests
 
DEFAULT_CROPINK_FEED_URL = (
    "https://backend.ballzy.eu/et/amfeed/feed/download"
    "?id=102&file=cropink_et.xml"
)
 
REQUEST_TIMEOUT = 120
SELLER_NAME = "Streetbrand OÜ"
TARGET_COUNTRY = "EE"

COLUMNS = [
    "item_id",
    "title",
    "description",
    "url",
    "image_url",
    "brand",
    "price",
    "availability",
    "seller_name",
    "target_countries",
    "is_eligible_search",
    "is_eligible_checkout",
    "is_ads_eligible",
]

# ---------------------------------------------------------------
# Combined EE + LV + LT feed with English links
# Source: Ballzy's own English product XML
# ---------------------------------------------------------------
BALTIC_FEED_URL = (
    "https://backend.ballzy.eu/en/amfeed/feed/download"
    "?id=101&file=cropink_en.xml"
)

BALTIC_OUTPUT = "chatgpt_ads_feed_baltics_en.csv"
# The same products split by business line. In Ads Manager use either
# these two or the combined file, not both.
BALTIC_LINE_OUTPUTS = {
    "lifestyle": "chatgpt_ads_feed_baltics_en_lifestyle.csv",
    "basketball": "chatgpt_ads_feed_baltics_en_basketball.csv",
}
BALTIC_TEST_OUTPUT = "chatgpt_ads_feed_baltics_en_test10.csv"

# OpenAI documents the list only as JSON (["EE","LV","LT"]), not for CSV.
# If Ads Manager rejects this value, use '["EE","LV","LT"]' instead.
BALTIC_TARGET_COUNTRIES = "EE,LV,LT"
STORE_COUNTRY = "EE"

# Prices and stock come from Ballzy's public shop API, because the
# prices in the XML are not kept up to date.
BALTIC_API_URL = "https://backend.ballzy.eu/graphql"
BALTIC_API_STORE = "en"
BALTIC_API_BATCH = 100
# Stop if the API knows fewer than this share of the shoes. That means
# the API has a problem, not that the shoes are gone.
BALTIC_MIN_FOUND = 0.6

BALTIC_API_QUERY = """
query($keys: [String]) {
  products(filter: {url_key: {in: $keys}}, pageSize: %d) {
    items {
      url_key
      stock_status
      price_range {
        minimum_price {
          regular_price { value currency }
          final_price { value }
        }
      }
    }
  }
}
""" % BALTIC_API_BATCH

BALTIC_COLUMNS = (
    COLUMNS[:COLUMNS.index("target_countries") + 1]
    + ["store_country"]
    + COLUMNS[COLUMNS.index("target_countries") + 1:]
    + ["sale_price"]
)

# Colour names that are still Estonian in the English XML.
COLOR_EN = {
    "beež": "beige",
    "roheliune": "green",
}

# Descriptions that say nothing about the product.
FILLER_DESCRIPTIONS = {
    "",
    "sportswear from the ballzy e-store.",
    "*special product!",
    "eritoode!",
}

AUDIENCES = {"men": "Men's", "women": "Women's", "kids": "Kids'"}

LIFESTYLE_SIZES = [1, 10, 50, 100, 250, 500, 1000]
BASKETBALL_SIZES = [1, 10, 50, 100, 250]

# Exact product types observed in the Ballzy XML.
# No title or description guessing.
ALLOWED_FOOTWEAR = {
    "lifestyle": {"street shoes", "boots"},
    "basketball": {"basketball shoes"},
}


def clean_text(text):
    if not text:
        return ""
    text = str(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(
        r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]",
        " ",
        text,
    )
    return " ".join(text.split()).strip()


def force_https(url):
    if not url:
        return ""
    url = url.strip()
    if url.lower().startswith("http://"):
        return "https://" + url[7:]
    return url


def get_text(item, xpath, namespaces=None):
    element = item.find(xpath, namespaces=namespaces)
    if element is not None and element.text:
        return element.text.strip()
    return ""


def get_custom_label(item, index, namespaces):
    value = get_text(item, f"custom_label_{index}")
    if value:
        return clean_text(value)
    return clean_text(
        get_text(
            item,
            f"g:custom_label_{index}",
            namespaces,
        )
    )


def parse_price(element):
    if element is None or not element.text:
        return ""

    value = " ".join(element.text.strip().split())
    match = re.match(
        r"^([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]{3})$",
        value,
    )

    if not match:
        return ""

    return f"{match.group(1)} {match.group(2).upper()}"


def parse_availability(element):
    if element is None or not element.text:
        return "in_stock"

    value = element.text.strip().lower()

    mapping = {
        "in stock": "in_stock",
        "in_stock": "in_stock",
        "out of stock": "out_of_stock",
        "out_of_stock": "out_of_stock",
        "preorder": "pre_order",
        "pre_order": "pre_order",
        "backorder": "backorder",
        "back_order": "backorder",
    }

    return mapping.get(value, "in_stock")


def get_business_line(item, namespaces):
    label = get_custom_label(
        item, 0, namespaces
    ).lower()

    if "lifestyle" in label:
        return "lifestyle"

    if "basketball" in label:
        return "basketball"

    return None


def is_target_footwear(item, line, namespaces):
    # Examples:
    # Women's Street Shoes
    # Men's Boots
    # Kids' Basketball Shoes

    product_type = clean_text(
        get_text(item, "g:product_type", namespaces)
    ).lower()

    product_type = re.sub(
        r"^(?:men's|women's|kids')\s+",
        "",
        product_type,
    )

    return product_type in ALLOWED_FOOTWEAR[line]


def download_feed(url):
    print(f"Downloading: {url}")

    response = requests.get(
        url,
        timeout=REQUEST_TIMEOUT,
        headers={
            "User-Agent": "Ballzy-OpenAI-Feed-Diagnostic/1.0"
        },
    )

    response.raise_for_status()

    print(
        f"Downloaded {len(response.content):,} bytes"
    )

    return response.content


def build_products(xml_data):
    root = ET.fromstring(xml_data)
    ns = {"g": "http://base.google.com/ns/1.0"}

    out = {
        "lifestyle": [],
        "basketball": [],
    }

    seen = set()

    total = 0
    ignored = 0
    non_footwear = 0
    invalid = 0
    dupes = 0

    for item in root.findall(".//item"):
        total += 1

        line = get_business_line(item, ns)

        if line is None:
            ignored += 1
            continue

        # Only export footwear from the selected
        # Lifestyle and Basketball categories.
        if not is_target_footwear(item, line, ns):
            non_footwear += 1
            continue

        product = {
            "item_id": clean_text(
                get_text(item, "g:id", ns)
            ),
            "title": clean_text(
                get_text(item, "g:title", ns)
            ),
            "description": clean_text(
                get_text(item, "g:description", ns)
            ),
            "url": force_https(
                get_text(item, "g:link", ns)
            ),
            "image_url": force_https(
                get_text(item, "g:image_link", ns)
            ),
            "brand": clean_text(
                get_text(item, "g:brand", ns)
            ),
            "price": parse_price(
                item.find("g:price", ns)
            ),
            "availability": parse_availability(
                item.find("g:availability", ns)
            ),
            "seller_name": SELLER_NAME,
            "target_countries": TARGET_COUNTRY,
            "is_eligible_search": "true",
            "is_eligible_checkout": "false",
            "is_ads_eligible": "true",
        }

        if not all(
            str(product[c]).strip()
            for c in COLUMNS
        ):
            invalid += 1
            continue

        if not product["url"].startswith("https://"):
            invalid += 1
            continue

        if not product["image_url"].startswith("https://"):
            invalid += 1
            continue

        if product["item_id"] in seen:
            dupes += 1
            continue

        seen.add(product["item_id"])
        out[line].append(product)

    print("\nSUMMARY")
    print(f"Total XML items:      {total:,}")
    print(f"Ignored categories:   {ignored:,}")
    print(f"Non-footwear items:   {non_footwear:,}")
    print(f"Invalid rows:         {invalid:,}")
    print(f"Duplicate IDs:        {dupes:,}")
    print(
        f"Valid Lifestyle:      "
        f"{len(out['lifestyle']):,}"
    )
    print(
        f"Valid Basketball:     "
        f"{len(out['basketball']):,}"
    )

    return out


def english_description(item, title, brand, kind, ns):
    """Clean the description; replace filler with product facts."""
    text = clean_text(
        html.unescape(get_text(item, "g:description", ns))
    )
    text = re.sub(
        r"\s*See more at ballzy\.eu\.?\s*$", "", text, flags=re.I
    )
    if text.lower() not in FILLER_DESCRIPTIONS:
        return text[:1].upper() + text[1:], False

    name = title
    if brand.lower() not in title.lower():
        name = f"{brand} {title}"

    # Unisex shoes sit under "Women's" in the category, so name an
    # audience only when the feed lists exactly one.
    audience = AUDIENCES.get(
        get_custom_label(item, 4, ns).lower(), ""
    )
    kind = f"{audience} {kind}".strip()
    kind = kind[:1].upper() + kind[1:]

    color = clean_text(get_text(item, "g:color", ns)).lower()
    color = COLOR_EN.get(color, color)
    # The feed contains a few numeric codes instead of colours.
    in_color = (
        f" in {color}" if re.fullmatch(r"[a-z ]+", color) else ""
    )

    return f"{name}. {kind}{in_color}, available at Ballzy.", True


def fetch_live_prices(url_keys):
    """Current price, sale price and stock per product page.

    Looks products up by page address, not SKU: a few SKUs contain a
    special space that the API search does not find.
    """
    live = {}
    for start in range(0, len(url_keys), BALTIC_API_BATCH):
        batch = url_keys[start:start + BALTIC_API_BATCH]
        for attempt in range(3):
            try:
                response = requests.post(
                    BALTIC_API_URL,
                    json={
                        "query": BALTIC_API_QUERY,
                        "variables": {"keys": batch},
                    },
                    headers={
                        "Store": BALTIC_API_STORE,
                        "User-Agent":
                            "Ballzy-OpenAI-Feed-Diagnostic/1.0",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                data = response.json()
                if data.get("errors"):
                    raise ValueError(f"shop API: {data['errors']}")
                items = data["data"]["products"]["items"]
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))

        for item in items:
            prices = item["price_range"]["minimum_price"]
            regular = float(prices["regular_price"]["value"] or 0)
            final = float(prices["final_price"]["value"] or 0)
            currency = prices["regular_price"]["currency"]
            if regular <= 0 or final <= 0:
                continue
            # price is always the regular price. sale_price is filled
            # only when the shop really charges less.
            live[item["url_key"]] = {
                "price": f"{max(regular, final):.2f} {currency}",
                "sale_price": (
                    f"{final:.2f} {currency}" if final < regular else ""
                ),
                "availability": (
                    "in_stock"
                    if item["stock_status"] == "IN_STOCK"
                    else "out_of_stock"
                ),
            }

    print(f"Shop API: live prices for {len(live):,} of {len(url_keys):,}")
    if len(live) < BALTIC_MIN_FOUND * len(url_keys):
        raise ValueError(
            f"shop API returned only {len(live)} of {len(url_keys)} shoes"
        )
    return live


def build_baltic_products(xml_data):
    """One row per product, valid for EE, LV and LT, with /en/ links."""
    root = ET.fromstring(xml_data)
    ns = {"g": "http://base.google.com/ns/1.0"}
    line_by_kind = {
        kind: line
        for line, kinds in ALLOWED_FOOTWEAR.items()
        for kind in kinds
    }

    candidates = []
    out = []
    by_line = {line: [] for line in ALLOWED_FOOTWEAR}
    seen = set()
    skipped = {
        "not footwear": 0,
        "no product photo": 0,
        "not an /en/ link": 0,
        "missing value": 0,
        "duplicate ID": 0,
        "no longer on ballzy.eu": 0,
    }
    rewritten = 0

    for item in root.findall(".//item"):
        # The English XML uses g:category, the Estonian g:product_type.
        category = get_text(item, "g:category", ns) or get_text(
            item, "category"
        ) or get_text(item, "g:product_type", ns)
        kind = re.sub(
            r"^(?:men's|women's|kids')\s+",
            "",
            clean_text(category).lower(),
        )
        if kind not in line_by_kind:
            skipped["not footwear"] += 1
            continue

        image_url = force_https(get_text(item, "g:image_link", ns))
        if not image_url.startswith("https://") or image_url.lower(
        ).split("?")[0].endswith("/logo.png"):
            skipped["no product photo"] += 1
            continue

        url = force_https(get_text(item, "g:link", ns))
        if not url.startswith("https://ballzy.eu/en/"):
            skipped["not an /en/ link"] += 1
            continue

        item_id = clean_text(get_text(item, "g:id", ns))
        title = clean_text(
            html.unescape(get_text(item, "g:title", ns))
        )
        brand = clean_text(
            html.unescape(get_text(item, "g:brand", ns))
        )
        description, was_rewritten = english_description(
            item, title, brand, kind, ns
        )

        product = {
            "item_id": item_id,
            "title": title,
            "description": description,
            "url": url,
            "image_url": image_url,
            "brand": brand,
            "seller_name": SELLER_NAME,
            "target_countries": BALTIC_TARGET_COUNTRIES,
            "store_country": STORE_COUNTRY,
            "is_eligible_search": "true",
            "is_eligible_checkout": "false",
            "is_ads_eligible": "true",
        }

        if not all(product.values()):
            skipped["missing value"] += 1
            continue

        if item_id in seen:
            skipped["duplicate ID"] += 1
            continue

        seen.add(item_id)
        candidates.append((line_by_kind[kind], product, was_rewritten))

    def url_key(product):
        return product["url"].split("?")[0].rstrip("/").split("/")[-1]

    live = fetch_live_prices([url_key(c[1]) for c in candidates])
    on_sale = 0
    for line, product, was_rewritten in candidates:
        current = live.get(url_key(product))
        if current is None:
            skipped["no longer on ballzy.eu"] += 1
            continue
        product.update(current)
        rewritten += was_rewritten
        on_sale += bool(product["sale_price"])
        out.append(product)
        by_line[line].append(product)

    print("\nBALTIC FEED (EE + LV + LT, EN links)")
    print(f"Valid products:        {len(out):,}")
    print(f"With a sale price:     {on_sale:,}")
    print(f"Descriptions replaced: {rewritten:,}")
    for reason, count in skipped.items():
        print(f"Skipped, {reason}: {count:,}")

    for line, items in by_line.items():
        if not items:
            raise ValueError(f"no valid {line} products")
    return out, by_line


def save_file(products, filename, columns=COLUMNS):
    df = pd.DataFrame(
        products,
        columns=columns,
    )

    df.to_csv(
        filename,
        index=False,
        encoding="utf-8",
        quoting=csv.QUOTE_MINIMAL,
        doublequote=True,
        lineterminator="\n",
    )

    print(
        f"{filename}: {len(df):,} rows / "
        f"{os.path.getsize(filename):,} bytes"
    )


def make_slices(products, prefix, sizes):
    for n in sizes:
        if len(products) >= n:
            save_file(
                products[:n],
                f"{prefix}_{n}.csv",
            )

    save_file(
        products,
        f"{prefix}_full.csv",
    )


def main():
    feed_url = os.environ.get(
        "CROPINK_FEED_URL",
        DEFAULT_CROPINK_FEED_URL,
    )

    # Optional local XML file for testing.
    # GitHub Actions continues using the live URL.
    local_file = os.environ.get("CROPINK_XML_FILE")

    if local_file:
        with open(local_file, "rb") as f:
            data = f.read()
    else:
        data = download_feed(feed_url)

    products = build_products(data)

    make_slices(
        products["lifestyle"],
        "openai_diag_lifestyle",
        LIFESTYLE_SIZES,
    )

    make_slices(
        products["basketball"],
        "openai_diag_basketball",
        BASKETBALL_SIZES,
    )

    save_file(
        products["lifestyle"],
        "chatgpt_ads_feed_lifestyle.csv",
    )

    save_file(
        products["basketball"],
        "chatgpt_ads_feed_basketball.csv",
    )

    # A problem here must not stop the other feeds in the workflow.
    # The previously published Baltic file then stays in place.
    try:
        baltic, baltic_by_line = build_baltic_products(
            download_feed(BALTIC_FEED_URL)
        )
        save_file(baltic, BALTIC_OUTPUT, BALTIC_COLUMNS)
        for line, filename in BALTIC_LINE_OUTPUTS.items():
            save_file(
                baltic_by_line[line], filename, BALTIC_COLUMNS
            )
        save_file(baltic[:10], BALTIC_TEST_OUTPUT, BALTIC_COLUMNS)
    except Exception as exc:
        print(f"::error::Baltic feed not updated: {exc}")

    print("\nTRY THESE IN THIS ORDER:")

    base = (
        "https://tanelneemoja.github.io/"
        "cropink_to_google/"
    )

    names = [
        BALTIC_TEST_OUTPUT,
        *BALTIC_LINE_OUTPUTS.values(),
        BALTIC_OUTPUT,
        "openai_diag_lifestyle_1.csv",
        "openai_diag_lifestyle_10.csv",
        "openai_diag_lifestyle_50.csv",
        "openai_diag_lifestyle_100.csv",
        "openai_diag_lifestyle_250.csv",
        "openai_diag_lifestyle_500.csv",
        "openai_diag_lifestyle_1000.csv",
        "openai_diag_lifestyle_full.csv",
        "openai_diag_basketball_1.csv",
        "openai_diag_basketball_10.csv",
        "openai_diag_basketball_50.csv",
        "openai_diag_basketball_100.csv",
        "openai_diag_basketball_250.csv",
        "openai_diag_basketball_full.csv",
    ]

    for name in names:
        print(base + name)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FATAL ERROR: {exc}")
        sys.exit(1)
