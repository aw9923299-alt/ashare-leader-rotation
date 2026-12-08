"""Domestic futures presets and conservative Phase 24 research rules."""

from dataclasses import dataclass

VOL_SESSIONS = 242
LEGACY_PRODUCTS = ("CU", "AL", "AU", "AG", "RB", "LH", "LC", "IF")
# P is the seventeenth commodity in this basket, adding palm oil to the
# agricultural sleeve alongside livestock and soybean meal.
MACRO_CTA_BUCKETS = {
    "ai_export_metals": ("CU", "AL", "SN", "NI"),
    "property_anti_involution": ("RB", "I", "FG", "LC", "PS"),
    "energy_shipping": ("SC", "MA", "EC"),
    "precious_metals": ("AU", "AG"),
    "agri_protein": ("LH", "M", "P"),
}
MACRO_PRODUCTS = tuple(product for products in MACRO_CTA_BUCKETS.values() for product in products)
ALL_PRODUCTS = (*MACRO_PRODUCTS, "IF")
PRESETS = {"legacy8": LEGACY_PRODUCTS, "macro17": MACRO_PRODUCTS, "all18": ALL_PRODUCTS}


@dataclass(frozen=True)
class ProductSpec:
    exchange: str
    margin_rate: float
    tick_size: float
    cash_settled: bool = False
    fee_rate: float = .00015


PRODUCT_SPECS = {
    "CU": ProductSpec("SHFE", .14, 10), "AL": ProductSpec("SHFE", .14, 5),
    "SN": ProductSpec("SHFE", .18, 10), "NI": ProductSpec("SHFE", .20, 10),
    "RB": ProductSpec("SHFE", .14, 1), "I": ProductSpec("DCE", .18, .5),
    "FG": ProductSpec("CZCE", .16, 1), "LC": ProductSpec("GFEX", .20, 50),
    "PS": ProductSpec("GFEX", .20, 5), "SC": ProductSpec("INE", .18, .1),
    "MA": ProductSpec("CZCE", .15, 1), "EC": ProductSpec("INE", .20, .1, True),
    "AU": ProductSpec("SHFE", .16, .02), "AG": ProductSpec("SHFE", .16, 1),
    "LH": ProductSpec("DCE", .16, 5), "M": ProductSpec("DCE", .12, 1),
    "P": ProductSpec("DCE", .14, 2), "IF": ProductSpec("CFFEX", .16, .2, True),
}

MICRO_PRODUCT_SPECS = {
    "TA": ProductSpec("CZCE", .12, 2., fee_rate=.00015),
    "C": ProductSpec("DCE", .12, 1., fee_rate=.00015),
}
ALL_PRODUCT_SPECS = PRODUCT_SPECS | MICRO_PRODUCT_SPECS
MICRO4_BUCKETS = {"black_building": ("RB", "FG"), "energy_chem": ("MA",), "agri": ("M",)}
MICRO6_BUCKETS = {"black_building": ("RB", "FG"), "energy_chem": ("MA", "TA"), "agri": ("M", "C")}
MICRO_PRESETS = {"micro4": ("RB", "FG", "MA", "M"), "micro6": ("RB", "FG", "MA", "M", "TA", "C")}
MICRO_BUCKETS = {"micro4": MICRO4_BUCKETS, "micro6": MICRO6_BUCKETS}
