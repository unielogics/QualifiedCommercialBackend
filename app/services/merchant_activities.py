"""Merchant processing classifications for the public fee-review form."""

from typing import NamedTuple


class MerchantActivity(NamedTuple):
    label: str
    sic: str | None
    naics: tuple[str, ...]


# These describe merchant processing only. No financing eligibility is implied.
PUBLIC_ACTIVITIES = {
    "hotels-motels": MerchantActivity("Hotels and motels", "7011", ("721110",)),
    "dental-practices": MerchantActivity("Dental practices", "8021", ("621210",)),
    "medical-practices": MerchantActivity("Medical clinics and physician practices", "8011", ("621111", "621112", "621491", "621493")),
    "optometry-practices": MerchantActivity("Optometry practices", "8042", ("621320",)),
    "apparel-stores": MerchantActivity("Apparel and accessory stores", "5699", ("458110",)),
    "produce-markets": MerchantActivity("Fruit and vegetable markets", "5431", ("445230",)),
    "garden-centers": MerchantActivity("Retail nurseries and garden stores", "5261", ("444240",)),
    "auto-body-shops": MerchantActivity("Auto body repair and paint shops", "7532", ("811121",)),
    "sports-clubs": MerchantActivity("Membership sports and recreation clubs", "7997", ("713940", "713910", "713990")),
    "marinas": MerchantActivity("Marinas", "4493", ("713930",)),
    "travel-agencies": MerchantActivity("Travel agencies", "4724", ("561510",)),
    "child-daycare": MerchantActivity("Child day care services", "8351", ("624410",)),
    "pest-control": MerchantActivity("Pest control services", "7342", ("561710",)),
    "funeral-services": MerchantActivity("Funeral homes and crematories", "7261", ("812210", "812220")),
}


def find_activity(activity_id: str | None, entries: list[dict]) -> MerchantActivity | None:
    for entry in entries:
        if entry.get("id") == activity_id:
            return MerchantActivity(
                entry["label"], entry.get("sic"), tuple(item["code"] for item in entry.get("naics", []))
            )
    return PUBLIC_ACTIVITIES.get(activity_id) if activity_id else None
