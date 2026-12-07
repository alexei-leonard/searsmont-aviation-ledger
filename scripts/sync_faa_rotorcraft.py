import io
import os
import re
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
import pandas as pd
import requests
from supabase import create_client

FAA_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


def fetch_existing_dossiers():
    """Returns (existing_map, max_seq_by_state) to preserve AK-020R / AL-011R IDs."""
    existing_map = {}
    max_seq = defaultdict(int)
    id_pattern = re.compile(r"^([A-Z]{2})-(\d+)R$")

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

        for row in res.data:
            op_key = (row["operator_name"].strip().upper(), row["state"].strip().upper())
            did = row["dossier_id"].strip()
            existing_map[op_key] = did

            match = id_pattern.match(did)
            if match:
                st, num = match.group(1), int(match.group(2))
                if num > max_seq[st]:
                    max_seq[st] = num

        if len(res.data) < page_size:
            break
        start += page_size

    return existing_map, max_seq


def classify_tier(total_helis: int, turbine_count: int) -> str:
    if turbine_count >= 5 or total_helis >= 10:
        return "Tier 1 - Fleet"
    if turbine_count >= 1:
        return "Tier 2 - Turbine"
    return "Tier 3 - Piston"


def main():
    print("Loading existing dossier IDs from Supabase...")
    existing_map, max_seq = fetch_existing_dossiers()
    print(f"Loaded {len(existing_map)} existing operators.")

    print("Downloading FAA ReleasableAircraft.zip...")
    resp = requests.get(FAA_URL, headers=HEADERS, timeout=120)
    resp.raise_for_status()

    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        with z.open("ACFTREF.txt") as f:
            acft = pd.read_csv(f, dtype=str, low_memory=False)
        with z.open("MASTER.txt") as f:
            master = pd.read_csv(f, dtype=str, low_memory=False)

    acft.columns = [c.strip() for c in acft.columns]
    master.columns = [c.strip() for c in master.columns]

    for col in ["CODE", "MFR", "MODEL", "NO-ENG"]:
        if col in acft.columns:
            acft[col] = acft[col].fillna("").str.strip()

    for col in [
        "N-NUMBER", "MFR MDL CODE", "TYPE AIRCRAFT", "TYPE ENGINE",
        "STATUS CODE", "NAME", "STREET", "CITY", "STATE", "ZIP CODE", "CERTIFICATION"
    ]:
        if col in master.columns:
            master[col] = master[col].fillna("").str.strip()

    rotors = master[
        (master["TYPE AIRCRAFT"] == "6")
        & (master["STATUS CODE"] == "V")
        & (master["STATE"].str.len() == 2)
        & (master["NAME"] != "")
    ].copy()

    rotors = rotors.merge(
        acft[["CODE", "MFR", "MODEL", "NO-ENG"]],
        left_on="MFR MDL CODE",
        right_on="CODE",
        how="left",
    )

    rotors["is_turbine"] = rotors["TYPE ENGINE"].isin(["2", "3", "4", "5"])
    rotors["is_twin"] = pd.to_numeric(rotors["NO-ENG"], errors="coerce").fillna(1) >= 2
    rotors["is_restricted"] = rotors["CERTIFICATION"].str.startswith("2")
    rotors["full_model"] = (rotors["MFR"].fillna("") + " " + rotors["MODEL"].fillna("")).str.strip()
    rotors["n_num"] = "N" + rotors["N-NUMBER"]

    grouped = []
    new_count = 0
    now_iso = datetime.now(timezone.utc).isoformat()

    for (name, state), grp in rotors.groupby(["NAME", "STATE"]):
        turbine_cnt = int(grp["is_turbine"].sum())
        if turbine_cnt == 0:
            continue

        op_key = (name.strip().upper(), state.strip().upper())
        if op_key in existing_map:
            dossier_id = existing_map[op_key]
        else:
            max_seq[state] += 1
            dossier_id = f"{state}-{max_seq[state]:03d}R"
            existing_map[op_key] = dossier_id
            new_count += 1

        total_helis = len(grp)
        twin_cnt = int(grp["is_twin"].sum())
        is_restr = bool(grp["is_restricted"].any())
        models = ", ".join(sorted(set(m for m in grp["full_model"] if m))[:10])
        tails = ", ".join(sorted(set(grp["n_num"]))[:20])
        first = grp.iloc[0]

        grouped.append({
            "dossier_id": dossier_id,
            "state": state,
            "city": first["CITY"] or None,
            "operator_name": name,
            "fleet_tier": classify_tier(total_helis, turbine_cnt),
            "total_helis": total_helis,
            "turbine_count": turbine_cnt,
            "twin_count": twin_cnt,
            "is_restricted": is_restr,
            "models": models or None,
            "tail_numbers": tails or None,
            "street_address": first["STREET"] or None,
            "zip_code": first["ZIP CODE"][:5] if first["ZIP CODE"] else None,
            "updated_at": now_iso,
        })

    print(f"Upserting {len(grouped)} operators ({new_count} newly minted dossier IDs)...")
    batch_size = 500
    for i in range(0, len(grouped), batch_size):
        supabase.table("us_aviation_operators").upsert(
            grouped[i : i + batch_size], on_conflict="dossier_id"
        ).execute()

    print("FAA Rotorcraft sync complete.")


if __name__ == "__main__":
    main()
