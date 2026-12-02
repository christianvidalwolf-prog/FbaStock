"""
Amazon Selling Partner API (SP-API) client for FBA Stock & Multi-Marketplace Sales.

Replaces SellerBoard CSV downloads with direct SP-API calls:
- FBA Inventory: GET_FBA_MYI_UNSUPPRESSED_INVENTORY_DATA (EU + UK)
- Sales (all marketplaces): GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL
"""

import csv
import gzip
import io
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

# Standard European retail marketplaces (excluding secondary/non-retail channels)
EU_RETAIL_MARKETPLACES = {
    "ES": "A1RKKUPIHCS9HS",
    "FR": "A13V1IB3VIYZZH",
    "DE": "A1PA6795UKMFR9",
    "IT": "APJ6JRA9NG5V4",
    "NL": "A1805IZSGTT6HS",
    "BE": "AMEN7PMS3EDWL",
    "PL": "A1C3SOZRARQ6R3",
    "SE": "A2NODRKZP88ZB9",
    "IE": "A28R8C7NBKEWEA",
    "GB": "A1F83G8C2ARO7P",
}

# UK is a separate FBA fulfillment network post-Brexit; EU continental shares Pan-EU pool
UK_MARKETPLACE_ID = "A1F83G8C2ARO7P"
EU_PRIMARY_MARKETPLACE_ID = "A1RKKUPIHCS9HS"

REGION_ENDPOINTS = {
    "eu": "https://sellingpartnerapi-eu.amazon.com",
    "na": "https://sellingpartnerapi-na.amazon.com",
    "fe": "https://sellingpartnerapi-fe.amazon.com",
}


def load_dotenv(env_path=None):
    """Load key=value pairs from .env into a dict without mutating os.environ."""
    if env_path is None:
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    env = {}
    if not os.path.exists(env_path):
        return env
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class SPAPIClient:
    def __init__(self, env_path=None):
        env = load_dotenv(env_path)
        self.client_id = (
            os.environ.get("LWA_CLIENT_ID")
            or os.environ.get("SP_API_LWA_APP_ID")
            or env.get("LWA_CLIENT_ID")
            or env.get("SP_API_LWA_APP_ID")
        )
        self.client_secret = (
            os.environ.get("LWA_CLIENT_SECRET")
            or os.environ.get("SP_API_LWA_CLIENT_SECRET")
            or env.get("LWA_CLIENT_SECRET")
            or env.get("SP_API_LWA_CLIENT_SECRET")
        )
        self.refresh_token = (
            os.environ.get("SP_API_REFRESH_TOKEN")
            or env.get("SP_API_REFRESH_TOKEN")
        )
        self.region = (
            os.environ.get("SP_API_REGION")
            or env.get("SP_API_REGION")
            or "eu"
        ).lower()
        self.base_url = REGION_ENDPOINTS.get(self.region, REGION_ENDPOINTS["eu"])

        if not all([self.client_id, self.client_secret, self.refresh_token]):
            raise RuntimeError(
                "Missing SP-API credentials in .env "
                "(need LWA_CLIENT_ID, LWA_CLIENT_SECRET, SP_API_REFRESH_TOKEN)"
            )

        self._access_token = None
        self._token_expires_at = 0.0

    def _get_access_token(self):
        if self._access_token and time.time() < self._token_expires_at - 60:
            return self._access_token

        resp = requests.post(
            "https://api.amazon.com/auth/o2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        self._access_token = payload["access_token"]
        self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))
        return self._access_token

    def _headers(self):
        return {
            "x-amz-access-token": self._get_access_token(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method, path, params=None, json_body=None, retries=4):
        url = self.base_url + path
        for attempt in range(retries):
            resp = requests.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=30,
            )
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = min(2 ** (attempt + 1), 30)
                print(f"  SP-API {resp.status_code} on {path}, retrying in {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()

    def get_active_marketplaces(self):
        """Return dict of {country_code: marketplace_id} for active EU retail marketplaces."""
        data = self._request("GET", "/sellers/v1/marketplaceParticipations")
        known_ids = set(EU_RETAIL_MARKETPLACES.values())
        active = {}
        for entry in data.get("payload", []):
            mp = entry.get("marketplace", {})
            part = entry.get("participation", {})
            mp_id = mp.get("id")
            cc = mp.get("countryCode")
            if part.get("isParticipating") and mp_id in known_ids:
                active[cc] = mp_id
        if not active:
            active["ES"] = EU_PRIMARY_MARKETPLACE_ID
        return active

    def _create_and_download_report(
        self,
        report_type,
        marketplace_ids,
        data_start_time=None,
        data_end_time=None,
        poll_interval=5,
        timeout_seconds=300,
    ):
        """Create an SP-API report, poll until DONE, and return its decoded text."""
        body = {
            "reportType": report_type,
            "marketplaceIds": marketplace_ids,
        }
        if data_start_time:
            body["dataStartTime"] = data_start_time
        if data_end_time:
            body["dataEndTime"] = data_end_time

        created = self._request("POST", "/reports/2021-06-30/reports", json_body=body)
        report_id = created["reportId"]

        deadline = time.time() + timeout_seconds
        report_doc_id = None
        while time.time() < deadline:
            status_resp = self._request("GET", f"/reports/2021-06-30/reports/{report_id}")
            status = status_resp.get("processingStatus")
            if status == "DONE":
                report_doc_id = status_resp.get("reportDocumentId")
                break
            if status in ("FATAL", "CANCELLED"):
                raise RuntimeError(f"Report {report_type} ({report_id}) ended with status {status}")
            if status == "DONE_NO_DATA":
                return ""
            time.sleep(poll_interval)

        if not report_doc_id:
            raise TimeoutError(f"Report {report_type} ({report_id}) timed out after {timeout_seconds}s")

        doc_info = self._request("GET", f"/reports/2021-06-30/documents/{report_doc_id}")
        doc_url = doc_info["url"]
        compression = doc_info.get("compressionAlgorithm")

        raw = requests.get(doc_url, timeout=60)
        raw.raise_for_status()
        content = raw.content
        if compression == "GZIP":
            content = gzip.decompress(content)

        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                return content.decode(enc)
            except UnicodeDecodeError:
                continue
        return content.decode("utf-8", errors="replace")

    def fetch_fba_inventory_total(self, active_marketplaces=None):
        """
        Fetch total FBA inventory across EU (Pan-EU pool via ES) + UK (separate pool if active).
        Returns a list of dicts compatible with sync_fba_report.py's expected SellerBoard columns:
          SKU, ASIN, Title, FBA/FBM Stock, Sent  to FBA, Reserved,
          Estimated Sales Velocity, Days  of stock  left, Recommended quantity for  reordering, ROI, %
        """
        if active_marketplaces is None:
            active_marketplaces = self.get_active_marketplaces()

        pools = []
        eu_mp = active_marketplaces.get("ES") or next(
            (mid for cc, mid in active_marketplaces.items() if mid != UK_MARKETPLACE_ID),
            EU_PRIMARY_MARKETPLACE_ID,
        )
        pools.append(("EU", [eu_mp]))
        if UK_MARKETPLACE_ID in active_marketplaces.values():
            pools.append(("UK", [UK_MARKETPLACE_ID]))

        merged = {}  # sku -> aggregated record

        for pool_name, mp_ids in pools:
            print(f"Fetching SP-API FBA inventory report for {pool_name} ({mp_ids[0]})...")
            try:
                tsv_text = self._create_and_download_report(
                    "GET_FBA_MYI_UNSUPPRESSED_INVENTORY_DATA",
                    marketplace_ids=mp_ids,
                )
            except Exception as exc:
                print(f"  Warning: Could not fetch FBA inventory for {pool_name}: {exc}")
                continue

            if not tsv_text.strip():
                print(f"  {pool_name}: no FBA inventory rows returned.")
                continue

            reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
            count = 0
            for row in reader:
                sku = (row.get("sku") or "").strip().upper()
                if not sku:
                    continue
                asin = (row.get("asin") or "").strip().upper()
                title = (row.get("product-name") or "").strip()

                def _num(key):
                    try:
                        return float(row.get(key) or 0)
                    except (ValueError, TypeError):
                        return 0.0

                fulfillable = _num("afn-fulfillable-quantity")
                inbound = (
                    _num("afn-inbound-working-quantity")
                    + _num("afn-inbound-shipped-quantity")
                    + _num("afn-inbound-receiving-quantity")
                )
                reserved = _num("afn-reserved-quantity")

                if sku not in merged:
                    merged[sku] = {
                        "SKU": sku,
                        "ASIN": asin,
                        "Title": title,
                        "FBA/FBM Stock": fulfillable,
                        "Sent  to FBA": inbound,
                        "Reserved": reserved,
                        "Estimated Sales Velocity": 0.0,
                        "Days  of stock  left": 0.0,
                        "Recommended quantity for  reordering": 0.0,
                        "ROI, %": 0.0,
                    }
                else:
                    merged[sku]["FBA/FBM Stock"] += fulfillable
                    merged[sku]["Sent  to FBA"] += inbound
                    merged[sku]["Reserved"] += reserved
                    if not merged[sku]["ASIN"] and asin:
                        merged[sku]["ASIN"] = asin
                    if not merged[sku]["Title"] and title:
                        merged[sku]["Title"] = title
                count += 1
            print(f"  {pool_name}: {count} FBA SKUs loaded.")

        rows = list(merged.values())
        print(f"Total merged FBA SKUs across EU+UK: {len(rows)}")
        return rows

    def fetch_orders_daily_sales(self, days=30, active_marketplaces=None):
        """
        Fetch orders across ALL active marketplaces for the last `days` days
        using GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL (in <=30-day chunks).
        Returns a DataFrame with columns: Date (dd/mm/YYYY), Marketplace, ASIN, SKU, UnitsOrganic, UnitsPPC
        (compatible with sales_history.csv).
        """
        if active_marketplaces is None:
            active_marketplaces = self.get_active_marketplaces()

        mp_ids = list(active_marketplaces.values())
        print(
            f"Fetching SP-API orders for last {days} days across {len(mp_ids)} marketplaces "
            f"({', '.join(sorted(active_marketplaces.keys()))})..."
        )

        now = datetime.now(timezone.utc)
        all_rows = []
        chunk_days = 30
        remaining = days
        end_dt = now

        while remaining > 0:
            span = min(chunk_days, remaining)
            start_dt = end_dt - timedelta(days=span)
            start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"  Requesting orders chunk {start_iso} -> {end_iso}...")
            tsv_text = self._create_and_download_report(
                "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL",
                marketplace_ids=mp_ids,
                data_start_time=start_iso,
                data_end_time=end_iso,
            )
            if tsv_text.strip():
                reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
                chunk_count = 0
                for row in reader:
                    status = (row.get("order-status") or "").strip().lower()
                    if status == "cancelled":
                        continue
                    sku = (row.get("sku") or "").strip().upper()
                    asin = (row.get("asin") or "").strip().upper()
                    if not sku:
                        continue
                    try:
                        qty = int(float(row.get("quantity") or 0))
                    except (ValueError, TypeError):
                        qty = 0
                    if qty <= 0:
                        continue

                    pdate_raw = (row.get("purchase-date") or "").strip()
                    try:
                        dt = datetime.fromisoformat(pdate_raw.replace("Z", "+00:00"))
                        date_str = dt.strftime("%d/%m/%Y")
                    except Exception:
                        continue

                    channel = (row.get("sales-channel") or "Amazon.es").strip()
                    all_rows.append(
                        {
                            "Date": date_str,
                            "Marketplace": channel,
                            "ASIN": asin,
                            "SKU": sku,
                            "UnitsOrganic": qty,
                            "UnitsPPC": 0,
                        }
                    )
                    chunk_count += 1
                print(f"    -> {chunk_count} order lines parsed.")
            end_dt = start_dt
            remaining -= span

        if not all_rows:
            return pd.DataFrame(
                columns=["Date", "Marketplace", "ASIN", "SKU", "UnitsOrganic", "UnitsPPC"]
            )

        df = pd.DataFrame(all_rows)
        grouped = (
            df.groupby(["Date", "Marketplace", "ASIN", "SKU"], as_index=False)[
                ["UnitsOrganic", "UnitsPPC"]
            ]
            .sum()
        )
        print(f"  Aggregated {len(grouped)} daily SKU/Marketplace sales rows from SP-API.")
        return grouped
