import csv
import html
import io
import os
import re
import sys
import xml.etree.ElementTree as ET

import pandas as pd
import requests
 
DEFAULT_CROPINK_FEED_URL = (
    "https://docs.google.com/spreadsheets/d/12Sm5z44rIO9orkzRvZkqnzuCC_LZ9arqZmbxySXc3FE/edit?gid=1053420020#gid=1053420020"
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
# Source: "EN" tab of the "Ballzy - Transform Cropink links" sheet
# ---------------------------------------------------------------
BALTIC_SHEET_ID = "12Sm5z44rIO9orkzRvZkqnzuCC_LZ9arqZmbxySXc3FE"
BALTIC_SHEET_GID = "1053420020"

# Used if the sheet can't be read. transform_feed.py writes this file
# to the repo with the same rows and columns as the EN tab.
BALTIC_FALLBACK_CSV = "ballzy_en_catalogue.csv"

BALTIC_OUTPUT = "chatgpt_ads_feed_baltics_en.csv"
BALTIC_TEST_OUTPUT = "chatgpt_ads_feed_baltics_en_test10.csv"

# OpenAI documents the list only as JSON (["EE","LV","LT"]), not for CSV.
# If Ads Manager rejects this value, use '["EE","LV","LT"]' instead.
BALTIC_TARGET_COUNTRIES = "EE,LV,LT"
STORE_COUNTRY = "EE"

# Off: sale prices in the sheet did not match ballzy.eu when checked.
INCLUDE_SALE_PRICE = False

BALTIC_COLUMNS = (
    COLUMNS[:COLUMNS.index("target_countries") + 1]
    + ["store_country"]
    + COLUMNS[COLUMNS.index("target_countries") + 1:]
    + (["sale_price"] if INCLUDE_SALE_PRICE else [])
)

COLOR_EN = {
    "pruun": "brown",
    "beež": "beige",
    "helesinine": "light blue",
    "roheliune": "green",
    "kamuflaaž": "camouflage",
}

ENGLISH_WORDS = set(
    "the and with for is are of to your you in this these that from".split()
)
ESTONIAN_WORDS = set(
    "ja on ning sa et mis oma kui see selle need jalatsid tossud "
    "sinu ka või spordiriided eritoode ballzy veebipoest".split()
)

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


def read_baltic_source():
    """Return the EN tab, or the matching catalogue CSV in the repo."""
    required = {
        "id", "title", "description", "link", "price",
        "availability", "brand", "product_type",
    }

    def parse(text):
        df = pd.read_csv(
            io.StringIO(text), dtype=str, keep_default_na=False
        )
        df.columns = [
            re.sub(r"^g:", "", str(c).strip()) for c in df.columns
        ]
        missing = required - set(df.columns)
        if missing:
            raise ValueError(f"missing columns: {sorted(missing)}")
        if df.empty:
            raise ValueError("no product rows")
        return df

    url = (
        f"https://docs.google.com/spreadsheets/d/{BALTIC_SHEET_ID}"
        f"/export?format=csv&gid={BALTIC_SHEET_GID}"
    )

    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        df = parse(response.content.decode("utf-8-sig"))
        print(f"Baltic source: Google Sheet EN tab ({len(df):,} rows)")
        return df
    except Exception as exc:
        print(
            "::warning::EN sheet not readable "
            f"({type(exc).__name__}). Is it shared as 'Anyone with the "
            f"link: Viewer'? Using {BALTIC_FALLBACK_CSV} instead."
        )

    with open(BALTIC_FALLBACK_CSV, encoding="utf-8-sig") as f:
        df = parse(f.read())
    print(f"Baltic source: {BALTIC_FALLBACK_CSV} ({len(df):,} rows)")
    return df


def english_description(row, title, brand):
    """Keep English copy; replace Estonian copy with product facts."""
    text = clean_text(html.unescape(row["description"]))
    text = re.sub(r"\s*Vaata lähemalt ballzy\.eu\.?\s*$", "", text)

    words = re.findall(r"[^\W\d_]+", text.lower())
    english = sum(w in ENGLISH_WORDS for w in words)
    estonian = sum(w in ESTONIAN_WORDS for w in words)
    if english > estonian:
        return text, False

    name = title
    if brand.lower() not in title.lower():
        name = f"{brand} {title}"

    color = clean_text(row.get("color", "")).lower()
    color = COLOR_EN.get(color, color)
    # The feed contains a few numeric codes instead of colours.
    in_color = f" in {color}" if color.isascii() and re.fullmatch(
        r"[a-z ]+", color
    ) else ""

    kind = clean_text(row["product_type"])
    kind = kind[:1] + kind[1:].lower()
    return f"{name}. {kind}{in_color}, available at Ballzy.", True


def build_baltic_products(xml_products):
    """One row per product, valid for EE, LV and LT, with /en/ links.

    Photos come from the XML because the sheet's Cropink images have
    a price printed on them.
    """
    images = {
        p["item_id"]: p["image_url"]
        for line in xml_products.values()
        for p in line
    }
    allowed = set().union(*ALLOWED_FOOTWEAR.values())

    out = []
    seen = set()
    skipped = {
        "not footwear": 0,
        "no product photo": 0,
        "not an /en/ link": 0,
        "missing value": 0,
        "duplicate ID": 0,
    }
    rewritten = 0

    for row in read_baltic_source().to_dict("records"):
        kind = re.sub(
            r"^(?:men's|women's|kids')\s+",
            "",
            clean_text(row["product_type"]).lower(),
        )
        if kind not in allowed:
            skipped["not footwear"] += 1
            continue

        item_id = clean_text(row["id"])
        image_url = images.get(item_id, "")
        if not image_url or image_url.lower().split("?")[0].endswith(
            "/logo.png"
        ):
            skipped["no product photo"] += 1
            continue

        url = force_https(row["link"])
        if not url.startswith("https://ballzy.eu/en/"):
            skipped["not an /en/ link"] += 1
            continue

        title = clean_text(html.unescape(row["title"]))
        brand = clean_text(html.unescape(row["brand"]))
        description, was_rewritten = english_description(
            row, title, brand
        )

        price = ET.Element("price")
        price.text = row["price"]
        availability = ET.Element("availability")
        availability.text = row["availability"]

        product = {
            "item_id": item_id,
            "title": title,
            "description": description,
            "url": url,
            "image_url": image_url,
            "brand": brand,
            "price": parse_price(price),
            "availability": parse_availability(availability),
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

        if INCLUDE_SALE_PRICE:
            sale = ET.Element("sale_price")
            sale.text = row.get("sale_price", "")
            sale_price = parse_price(sale)
            if sale_price and not (
                0 < float(sale_price.split()[0])
                < float(product["price"].split()[0])
            ):
                sale_price = ""
            product["sale_price"] = sale_price

        seen.add(item_id)
        rewritten += was_rewritten
        out.append(product)

    print("\nBALTIC FEED (EE + LV + LT, EN links)")
    print(f"Valid products:       {len(out):,}")
    print(f"Descriptions replaced: {rewritten:,}")
    for reason, count in skipped.items():
        print(f"Skipped, {reason}: {count:,}")

    if not out:
        raise ValueError("no valid products")
    return out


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
        baltic = build_baltic_products(products)
        save_file(baltic, BALTIC_OUTPUT, BALTIC_COLUMNS)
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
