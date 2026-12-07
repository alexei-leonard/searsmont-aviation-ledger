import io
import os
import re
import zipfile
from datetime import datetime, timezone
import requests
from supabase import create_client

FCC_URL = "https://data.fcc.gov/download/pub/uls/complete/l_coast.zip"
TARGET_SERVICES = {"AA", "AF", "AR"}  # Aviation Auxiliary, Aeronautical/Fixed, Radionavigation

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


def normalize_name(name: str) -> str:
    if not name:
        return ""
    s = name.upper()
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    s = re.sub(r"\b(LLC|INC|CORP|CORPORATION|CO|COMPANY|LP|LTD|TRUSTEE|DBA)\b", "", s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_all_operators():
    rows = []
    page_size = 1000
    start = 0
    while True:
        res = (
            supabase.table("us_aviation_operators")
            .select("dossier_id, operator_name, state")
            .range(start, start + page_size - 1)
            .execute()
        )
        if not res.data:
            break
        rows.extend(res.data)
        if len(res.data) < page_size:
            break
        start += page_size
    return rows


def main():
    print("Downloading FCC l_coast.zip (Maritime Coast & Aviation Ground)...")
    resp = requests.get(FCC_URL, timeout=180)
    resp.raise_for_status()

    active_sys_ids = set()
    fcc_entities = set()

    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        # 1. Parse HD.dat (License Header) for Active ('A') Part 87 Ground Stations
        with z.open("HD.dat") as f:
            for raw_line in f:
                parts = raw_line.decode("latin-1", errors="ignore").split("|")
                if len(parts) > 6:
                    sys_id = parts[1].strip()
                    status = parts[5].strip()
                    service_code = parts[6].strip()
                    if status == "A" and service_code in TARGET_SERVICES:
                        active_sys_ids.add(sys_id)

        print(f"Found {len(active_sys_ids)} active FCC Part 87 ground station licenses.")

        # 2. Parse EN.dat (Entity) for matching licensee names & states
        with z.open("EN.dat") as f:
            for raw_line in f:
                parts = raw_line.decode("latin-1", errors="ignore").split("|")
                if len(parts) > 17:
                    sys_id = parts[1].strip()
                    if sys_id in active_sys_ids:
                        entity_name = normalize_name(parts[7].strip())
                        state = parts[17].strip().upper()
                        if entity_name and len(state) == 2:
                            fcc_entities.add((entity_name, state))

    print(f"Unique active FCC ground station entities: {len(fcc_entities)}")

    # 3. Cross-match against Supabase us_aviation_operators
    operators = fetch_all_operators()
    now_iso = datetime.now(timezone.utc).isoformat()
    updates = []

    for op in operators:
        norm = normalize_name(op["operator_name"])
        st = (op["state"] or "").strip().upper()
        if (norm, st) in fcc_entities:
            updates.append({
                "dossier_id": op["dossier_id"],
                "state": op["state"],
                "operator_name": op["operator_name"],
                "has_active_fcc": True,
                "updated_at": now_iso,
            })

    print(f"Matched {len(updates)} operators with active FCC Part 87 ground stations.")
    batch_size = 500
    for i in range(0, len(updates), batch_size):
        supabase.table("us_aviation_operators").upsert(
            updates[i : i + batch_size], on_conflict="dossier_id"
        ).execute()

    print("FCC Ground Station sync complete.")


if __name__ == "__main__":
    main()
