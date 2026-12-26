"""Idempotently import Twiggy Genie demo catalogue into existing Firestore.

Usage: python scripts/import_twiggy_dataset.py path/to/twiggy_genie_v1.zip
Existing restaurant documents with the same dataset IDs are updated; unrelated
restaurant documents are untouched. Dataset text is stored as untrusted data.
"""
import argparse
import json
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.firestore import get_db, put_many, setup_error


def load_dataset(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        root = "twiggy_genie_v1/"
        restaurants = json.loads(archive.read(root + "restaurants.json"))
        dishes = json.loads(archive.read(root + "dishes.json"))
        intents = json.loads(archive.read(root + "intents.json"))
    grouped = defaultdict(list)
    for dish in dishes:
        grouped[dish["restaurant_id"]].append({
            "id": dish["id"], "name": dish["name"],
            "description": "", "category": "Menu",
            "price": round(float(dish["price"]) * 100),
            "available": True, "veg_type": dish.get("veg_type"),
            "dietary_category": "jain" if dish.get("jain_friendly") else dish.get("veg_type"),
            "vegetarian": dish.get("veg_type") == "veg",
            "jain_friendly": bool(dish.get("jain_friendly")),
            "spice_level": dish.get("spice_level"),
            "allergens": [str(a).casefold() for a in dish.get("allergens", [])],
            "prep_minutes": dish.get("prep_minutes"), "rating": dish.get("rating"),
            "dataset_source": "twiggy_genie_v1",
        })
    records = []
    for restaurant in restaurants:
        rid = restaurant["id"]
        records.append(("restaurants", rid, {
            "name": restaurant["name"],
            "slug": "twiggy-" + rid.casefold(),
            "description": restaurant.get("description", ""),
            "cuisine": restaurant.get("cuisine", ""),
            "city": restaurant.get("city", ""),
            "area": restaurant.get("city", ""),
            "address": restaurant.get("city", ""),
            "location": {"lat": restaurant.get("lat"), "lng": restaurant.get("lng")},
            "rating": restaurant.get("rating"),
            "open_hours": restaurant.get("open_hours", ""),
            "verified": True, "is_open": bool(restaurant.get("is_open")),
            "account_status": "active", "packaging_fee": 0,
            "price_band": restaurant.get("price_band"),
            "sample": True, "dataset_source": "twiggy_genie_v1",
            "items": grouped.get(rid, []),
        }))
    return records, intents


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", help="Official Twiggy dataset ZIP")
    args = parser.parse_args()
    if not get_db():
        raise SystemExit(setup_error() or "Firestore unavailable")
    records, intents = load_dataset(args.archive)
    # Firestore batches support at most 500 writes.
    for offset in range(0, len(records), 400):
        put_many(records[offset:offset + 400])
    print(f"Imported {len(records)} restaurants and {sum(len(r[2]['items']) for r in records)} dishes.")
    print(f"Loaded {len(intents)} evaluation intents from the archive (not run).")


if __name__ == "__main__":
    main()
