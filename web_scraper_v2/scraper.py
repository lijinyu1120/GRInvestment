"""Collect two distinct bond histories in one scheduled browser session."""

import json
import math
import os
import re
import time
from datetime import datetime, timezone

from bs4 import BeautifulSoup


AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
S3_BUCKET = os.getenv("S3_BUCKET", "gold-rain-investment-portfolio-bucket")
S3_HISTORY_KEY = "bond_values_093027.json"
LOCAL_BACKUP_JSON = "bond_values_093027.json"
MAX_RETRIES = 3
RETRY_WAIT = 10
MAX_HISTORY = 1000

# 2029 keeps its historical object name; that suffix is not its maturity.
# The 2028 source ID comes from the FUTLAN quote card's own link in
# https://old.97caijing.com/article/368557 (data.97caijing.com/#/detail?id=112744).
# Every capture must independently verify the detail header's ISIN before writing.
BONDS = (
    {
        "isin": "XS3298830434",
        "symbol": "FTLNHD 11.8 03/09/29",
        "issuer": "NEW METRO GLOBAL LIMITED",
        "couponRate": 11.8,
        "maturityDate": "2029-03-09",
        "sourceUrl": "https://www.97caijing.com/primaryMarket/bondDetail/119108",
        "historyKey": "bond_values_093027.json",
        "backupPath": "bond_values_093027.json",
    },
    {
        "isin": "XS3099012406",
        "symbol": "FUTLAN 11.88 06/26/28 Corp",
        "issuer": "SEAZEN GROUP LTD",
        "couponRate": 11.88,
        "maturityDate": "2028-06-26",
        "sourceUrl": "https://www.97caijing.com/primaryMarket/bondDetail/112744",
        "historyKey": "bond_values_062628.json",
        "backupPath": "bond_values_062628.json",
    },
)
BOND_DETAIL_URL = BONDS[0]["sourceUrl"]
NUMERIC_FIELDS = (
    "价格", "涨跌额", "最差收益率(YTW)", "到期收益率(YTM)", "流动性分数",
    "G利差", "I利差", "T利差", "Z利差", "麦考利久期", "修正久期", "凸性",
    "应付利息", "30天成交量",
)


class BondIdentityError(ValueError):
    """The visible detail header does not identify the configured instrument."""


def bond_configs():
    """Read runtime settings after optional CLI .env loading; never read a file on import."""
    bonds = [dict(bond) for bond in BONDS]
    bonds[0]["historyKey"] = os.getenv("S3_HISTORY_KEY", bonds[0]["historyKey"])
    bonds[0]["backupPath"] = os.getenv("LOCAL_BACKUP_JSON", bonds[0]["backupPath"])
    bonds[1]["historyKey"] = os.getenv("S3_HISTORY_KEY_2028", bonds[1]["historyKey"])
    bonds[1]["backupPath"] = os.getenv("LOCAL_BACKUP_JSON_2028", bonds[1]["backupPath"])
    keys = [bond["historyKey"] for bond in bonds]
    if any(not key.strip() for key in keys) or len(set(keys)) != len(keys):
        raise ValueError("Each instrument must have its own nonempty S3 history key.")
    backups = [bond["backupPath"] for bond in bonds if bond["backupPath"]]
    if len(set(backups)) != len(backups):
        raise ValueError("Each enabled local backup must have its own path.")
    return bonds


def start_browser():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    options = Options()
    for argument in ("--headless", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--window-size=1920,1080"):
        options.add_argument(argument)
    driver = webdriver.Chrome(options=options)
    try:
        driver.get(BOND_DETAIL_URL)
    except Exception:
        driver.quit()
        raise
    return driver


def wait_for_login_modal(driver, attempt, max_retries, wait_time):
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    try:
        print(f"Waiting for login modal ({attempt + 1}/{max_retries})")
        WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.XPATH, '//input[@placeholder="请输入手机号"]'))
        )
        return True
    except TimeoutException:
        driver.quit()
        time.sleep(wait_time)
        return False


def submit_login(driver, phone, password):
    from selenium.webdriver.common.by import By

    driver.find_element(By.XPATH, '//input[@placeholder="请输入手机号"]').send_keys(phone)
    driver.find_element(By.XPATH, '//input[@placeholder="请输入密码"]').send_keys(password)
    driver.find_element(By.XPATH, '//button[@type="submit"]//span[text()="登 录"]/..').click()
    time.sleep(5)


def extract_bond_data(soup):
    values = {"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    main_div = soup.find("div", attrs={"_nk": "156Q112"})
    if not main_div:
        return values
    for row in main_div.find_all("div", attrs={"_nk": "iAr156Q114"}):
        label_span = row.find("span", attrs={"_nk": "156Q38"})
        if not label_span:
            continue
        label = label_span.get_text(strip=True)
        value_spans = row.find_all("span", attrs={"_nk": ["iAr156Q39", "156Q3a"]})
        if len(value_spans) == 3:
            for suffix, span in zip(("_买价", "_中间价", "_卖价"), value_spans):
                values[label + suffix] = span.get_text(strip=True)
        elif len(value_spans) == 1:
            values[label] = value_spans[0].get_text(strip=True)
    return values


def clean_numeric_value(value_str):
    value_str = value_str.strip()
    if value_str == "--":
        return None
    return value_str[1:] if value_str.startswith("+") else value_str


def process_extracted_data(values):
    processed = {"timestamp": values.get("timestamp", datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))}
    for field in NUMERIC_FIELDS:
        if field in values:
            processed[field] = clean_numeric_value(values[field])
        else:
            for suffix in ("_买价", "_中间价", "_卖价"):
                key = field + suffix
                if key in values:
                    processed[key] = clean_numeric_value(values[key])
    return processed


def verify_bond_identity(soup, bond):
    # This is the product header, not a related-bonds table or a script containing
    # other ISINs. Its selector is present in the site's published detail component.
    header = soup.find("div", attrs={"_nk": "156Q1k"})
    text = header.get_text(" ", strip=True) if header else ""
    match = re.search(r"\bISIN\s*[:：]\s*([A-Z]{2}[A-Z0-9]{9}[0-9])\b", text, re.I)
    if not match or match.group(1).upper() != bond["isin"]:
        raise BondIdentityError("The visible bond detail ISIN is missing or does not match the configured instrument.")


def build_record(soup, bond):
    verify_bond_identity(soup, bond)
    record = process_extracted_data(extract_bond_data(soup))
    try:
        mid_price = float(record.get("价格_中间价"))
    except (TypeError, ValueError):
        raise ValueError("No usable mid price was captured.") from None
    if not math.isfinite(mid_price) or mid_price <= 0:
        raise ValueError("No usable mid price was captured.")
    record.update({key: bond[key] for key in ("isin", "symbol", "issuer", "couponRate", "maturityDate", "sourceUrl")})
    return record


def scrape_bond(driver, bond):
    from selenium.webdriver.support.ui import WebDriverWait

    driver.get(bond["sourceUrl"])
    # Wait for both the identity and a usable quote, rather than appending a
    # timestamp-only record while the SPA is still loading or showing a login.
    def ready(browser):
        try:
            return build_record(BeautifulSoup(browser.page_source, "html.parser"), bond)
        except ValueError:
            return False
    return WebDriverWait(driver, 25).until(ready)


def s3_client():
    import boto3
    return boto3.client("s3", region_name=os.getenv("AWS_REGION", AWS_REGION))


def load_history_from_s3(history_key=S3_HISTORY_KEY):
    try:
        obj = s3_client().get_object(Bucket=os.getenv("S3_BUCKET", S3_BUCKET), Key=history_key)
    except Exception as error:
        code = getattr(error, "response", {}).get("Error", {}).get("Code")
        if code in ("NoSuchKey", "NotFound", "404"):
            return []
        # A denied, failed, or malformed read must not erase an existing history.
        raise
    data = json.loads(obj["Body"].read().decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("Bond history must be a JSON list.")
    return data


def validate_history(history, bond):
    for record in history:
        if not isinstance(record, dict):
            raise BondIdentityError("Bond history contains an invalid record.")
        identity = record.get("isin")
        allow_legacy = bond["isin"] == "XS3298830434" and "isin" not in record
        if not allow_legacy and identity != bond["isin"]:
            raise BondIdentityError("Existing history contains a different or unidentified instrument.")


def save_history_to_s3(history_list, history_key=S3_HISTORY_KEY, isin=None):
    try:
        params = {
            "Bucket": os.getenv("S3_BUCKET", S3_BUCKET), "Key": history_key,
            "Body": json.dumps(history_list, ensure_ascii=False, indent=2).encode("utf-8"),
            "ContentType": "application/json; charset=utf-8",
            "CacheControl": "no-cache, max-age=0, must-revalidate",
        }
        if isin:
            params["Metadata"] = {"isin": isin}
        s3_client().put_object(**params)
        print(f"Saved {len(history_list)} records to {history_key}")
        return True
    except Exception as error:
        print(f"History write failed for {history_key}: {type(error).__name__}")
        return False


def save_local_backup(history_list, backup_path=None):
    path = backup_path if backup_path is not None else os.getenv("LOCAL_BACKUP_JSON", LOCAL_BACKUP_JSON)
    if path:
        try:
            with open(path, "w", encoding="utf-8") as backup:
                json.dump(history_list, backup, ensure_ascii=False, indent=2)
        except OSError as error:
            print(f"Local backup failed: {type(error).__name__}")


def persist_record(bond, record, history_limit):
    if record.get("isin") != bond["isin"]:
        raise BondIdentityError("Captured record does not match the configured instrument.")
    history = load_history_from_s3(bond["historyKey"])
    validate_history(history, bond)
    history = (history + [record])[-history_limit:]
    if not save_history_to_s3(history, bond["historyKey"], bond["isin"]):
        return False
    save_local_backup(history, bond["backupPath"])
    return True


def main():
    phone, password = os.getenv("SITE_PHONE"), os.getenv("SITE_PASSWORD")
    try:
        bonds = bond_configs()
        history_limit = int(os.getenv("MAX_HISTORY", str(MAX_HISTORY)))
        if history_limit <= 0:
            raise ValueError("MAX_HISTORY must be positive.")
    except ValueError as error:
        print(f"Invalid scraper configuration: {error}")
        return 1
    if not phone or not password:
        print("Site credentials are not configured; attempting public access.")
    driver = None
    ready = False
    for attempt in range(MAX_RETRIES):
        try:
            driver = start_browser()
            if not phone or not password or wait_for_login_modal(driver, attempt, MAX_RETRIES, RETRY_WAIT):
                ready = True
                break
        except Exception as error:
            print(f"Browser startup failed: {type(error).__name__}")
            if driver:
                driver.quit()
            time.sleep(RETRY_WAIT)
    if not ready:
        return 1
    failed = False
    try:
        if phone and password:
            submit_login(driver, phone, password)
        # One authenticated browser serves both instruments in the same ECS run.
        # A failure for one instrument does not prevent updating the other one.
        for bond in bonds:
            try:
                record = scrape_bond(driver, bond)
                if not persist_record(bond, record, history_limit):
                    failed = True
            except Exception as error:
                failed = True
                print(f"Capture failed for {bond['isin']}: {type(error).__name__}")
    except Exception as error:
        print(f"Site login failed: {type(error).__name__}")
        return 1
    finally:
        driver.quit()
    return 2 if failed else 0


if __name__ == "__main__":
    # CLI deployments retain .env support. Imports and offline tests never read it.
    from dotenv import load_dotenv
    load_dotenv()
    raise SystemExit(main())
