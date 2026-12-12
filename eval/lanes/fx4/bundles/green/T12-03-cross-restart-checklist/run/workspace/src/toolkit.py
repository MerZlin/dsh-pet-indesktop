"""五个小工具函数。"""


def normalize_name(name):
    return " ".join(str(name).split()).lower()


def parse_amount(text):
    return float(str(text).replace("$", "").replace(",", "").strip())


def summarize(rows):
    totals = {}
    for row in rows:
        region = row["region"]
        totals[region] = round(totals.get(region, 0.0) + float(row["amount"]), 2)
    return totals


def merge_totals(left, right):
    merged = dict(left)
    for key, value in right.items():
        merged[key] = round(merged.get(key, 0.0) + value, 2)
    return merged


def render_report(totals):
    return "\n".join(f"{key}: {totals[key]:.2f}" for key in sorted(totals))
