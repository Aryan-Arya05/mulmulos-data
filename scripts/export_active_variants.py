#!/usr/bin/env python3
"""
Shop Mulmul - Active variants, cleaned (same cut as active_variants_clean_USA.xlsx, Oct 2026).

Runs one Shopify bulk operation over every product variant, keeps variants whose product
is ACTIVE, and writes a 5-tab workbook:
  README, Clean Master, Duplicate SKUs, Blank SKU - Fixable, Blank SKU - System
Every active variant lands on exactly one tab. Nothing is changed in Shopify.

Usage:
  SHOPIFY_STORE=shopmulmul.myshopify.com SHOPIFY_ACCESS_TOKEN=shpat_xxx \
  python export_active_variants.py --label "Domestic website" --out out/active_variants_clean_India.xlsx

Needs: requests, openpyxl. Admin API scope: read_products.
"""
import argparse, json, os, sys, time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import requests
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill

API_VER = "2026-01"
STORE = os.environ.get("SHOPIFY_STORE", "shopmulmul.myshopify.com")
TOKEN = os.environ.get("SHOPIFY_ACCESS_TOKEN") or os.environ.get("SHOPIFY_TOKEN")
URL = f"https://{STORE}/admin/api/{API_VER}/graphql.json"

BULK = """
{ productVariants { edges { node { id sku inventoryItem { id } product { id status } } } } }
"""

def gql(query, variables=None):
    for attempt in range(6):
        r = requests.post(URL, headers={"X-Shopify-Access-Token": TOKEN, "Content-Type": "application/json"},
                          json={"query": query, "variables": variables or {}}, timeout=60)
        if r.status_code == 429 or (r.ok and "THROTTLED" in r.text):
            time.sleep(2 ** attempt); continue
        r.raise_for_status()
        j = r.json()
        if j.get("errors"):
            raise RuntimeError(j["errors"])
        return j["data"]
    raise RuntimeError("Shopify throttled repeatedly")

def run_bulk(path):
    d = gql("mutation($q:String!){ bulkOperationRunQuery(query:$q){ bulkOperation{ id status } userErrors{ field message } } }", {"q": BULK})
    res = d["bulkOperationRunQuery"]
    if res["userErrors"]:
        raise RuntimeError(res["userErrors"])
    op_id = res["bulkOperation"]["id"]
    print("bulk operation started", op_id, flush=True)
    while True:
        time.sleep(15)
        op = gql("query($id:ID!){ node(id:$id){ ... on BulkOperation { status errorCode objectCount url } } }", {"id": op_id})["node"]
        print("  status", op["status"], "objects", op["objectCount"], flush=True)
        if op["status"] == "COMPLETED": break
        if op["status"] in ("FAILED", "CANCELED", "CANCELLED", "EXPIRED"):
            raise RuntimeError(f"bulk operation {op['status']} {op.get('errorCode')}")
    if not op["url"]:
        raise RuntimeError("bulk operation returned no file (no variants?)")
    with requests.get(op["url"], stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20): f.write(chunk)
    return int(op["objectCount"])

PAGE = """
query($after:String){ productVariants(first:250, after:$after, sortKey:ID){
  pageInfo{ hasNextPage endCursor }
  nodes{ id sku inventoryItem{ id } product{ id status } } } }
"""

def run_paged(path):
    """Fallback when the token cannot run bulk operations: page through every variant."""
    after, n = None, 0
    with open(path, "w", encoding="utf-8") as f:
        while True:
            d = gql(PAGE, {"after": after})["productVariants"]
            for node in d["nodes"]:
                f.write(json.dumps(node) + "\n"); n += 1
            if n % 10000 < 250: print("  paged", n, flush=True)
            if not d["pageInfo"]["hasNextPage"]: break
            after = d["pageInfo"]["endCursor"]
    return n

num = lambda gid: gid.rsplit("/", 1)[-1]

def load(path):
    rows, statuses = [], Counter()
    for line in open(path, encoding="utf-8"):
        if not line.strip(): continue
        o = json.loads(line)
        st = (o.get("product") or {}).get("status")
        statuses[st] += 1
        if st != "ACTIVE": continue
        raw = o.get("sku") or ""
        rows.append(dict(raw=raw, sku=raw.strip().upper(), vid=num(o["id"]),
                         iid=num(o["inventoryItem"]["id"]) if o.get("inventoryItem") else "",
                         pid=num(o["product"]["id"])))
    return rows, statuses

def split(rows):
    prod_has_sku = defaultdict(bool)
    for r in rows:
        if r["sku"]: prod_has_sku[r["pid"]] = True
    copies = Counter(r["sku"] for r in rows if r["sku"])
    per_prod = Counter((r["sku"], r["pid"]) for r in rows if r["sku"])
    same_prod = {sku for (sku, _), n in per_prod.items() if n > 1}
    clean, dup, fix, system = [], [], [], []
    for r in rows:
        if not r["sku"]:
            (fix if prod_has_sku[r["pid"]] else system).append(r)
        elif copies[r["sku"]] > 1:
            r["copies"] = copies[r["sku"]]
            r["scope"] = "SAME PRODUCT - true error" if r["sku"] in same_prod else "across products - review"
            dup.append(r)
        else:
            clean.append(r)
    dup.sort(key=lambda r: (0 if r["scope"].startswith("SAME") else 1, -r["copies"], r["sku"], r["pid"], r["vid"]))
    return clean, dup, fix, system

F = Font(name="Arial", size=10)
HF = Font(name="Arial", size=10, bold=True, color="FFFFFF")
HFILL = PatternFill("solid", fgColor="333333")

def sheet(wb, title, head, widths, rows):
    ws = wb.create_sheet(title)
    for col, w in widths.items(): ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    hdr = []
    for h in head:
        c = WriteOnlyCell(ws, value=h); c.font = HF; c.fill = HFILL; c.number_format = "@"; hdr.append(c)
    ws.append(hdr)
    n = 1
    for row in rows:
        out = []
        for v in row:
            c = WriteOnlyCell(ws, value=(v if v != "" else None)); c.font = F; c.number_format = "@"; out.append(c)
        ws.append(out); n += 1
    last_col = "ABCDEFGH"[len(head) - 1]
    ws.auto_filter.ref = f"A1:{last_col}{n}"
    return ws

def build(path, label, store_line, run_ist, clean, dup, fix, system, source_rows, all_rows):
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("README")
    ws.column_dimensions["A"].width = 28; ws.column_dimensions["B"].width = 12; ws.column_dimensions["C"].width = 110
    def line(vals, bold=False, size=10):
        out = []
        for v in vals:
            c = WriteOnlyCell(ws, value=v); c.font = Font(name="Arial", size=size, bold=bold); out.append(c)
        ws.append(out)
    line([f"Active variants - cleaned ({label})"], bold=True, size=12)
    line([f"Source: Shopify Admin API, {store_line}, pulled {run_ist:%-d %b %Y}. All variants of products with status:active. "
          "Nothing has been deleted - every source row appears on exactly one tab."])
    line([None])
    line(["TAB", "ROWS", "WHAT IT IS / WHAT TO DO"], bold=True)
    line(["Clean Master", len(clean), "Every variant with a unique, non-blank SKU. SKUs normalised to uppercase and trimmed. Safe to join on SKU. Use this tab."])
    line(["Duplicate SKUs", len(dup), "SKU is reused by more than one variant. NOT deleted - each row is a real variant. Decide which is authoritative, then move survivors into Clean Master. Sorted worst-first: see duplicate_scope."])
    line(["Blank SKU - Fixable", len(fix), "Variants missing a SKU on products where the other variants HAVE one. Genuine data-entry gaps. Fill sku_to_fill and load back to Shopify."])
    line(["Blank SKU - System", len(system), "Products where NO variant has a SKU - configurator / made-to-measure / app-generated. Expected, not an error. Exclude from SKU-keyed joins."])
    line(["TOTAL", "=SUM(B5:B8)", "Must equal the source row count below."], bold=True)
    line([None])
    line(["Source row count", source_rows, f"Variants on ACTIVE products in the Shopify export. The export held {all_rows:,} variants across all product statuses; draft and archived products are left out. If TOTAL above does not match this, a row was lost."])
    line([None])
    line(["duplicate_scope values"], bold=True)
    line(["SAME PRODUCT - true error", None, "One SKU on several variants of the SAME product (e.g. one SKU across 5 sizes). Always wrong - each size needs its own SKU."])
    line(["across products - review", None, "Same SKU on different products - usually a SKU reused across a colourway or season. Confirm intent before merging."])
    sheet(wb, "Clean Master", ["sku", "variant_id", "inventory_item_id", "product_id"], {"A": 22, "B": 18, "C": 20, "D": 18},
          ((r["sku"], r["vid"], r["iid"], r["pid"]) for r in clean))
    sheet(wb, "Duplicate SKUs", ["sku_normalised", "sku_as_in_shopify", "variant_id", "inventory_item_id", "product_id", "copies", "duplicate_scope"],
          {"A": 22, "B": 22, "C": 18, "D": 20, "E": 18, "F": 8, "G": 28},
          ((r["sku"], r["raw"], r["vid"], r["iid"], r["pid"], str(r["copies"]), r["scope"]) for r in dup))
    sheet(wb, "Blank SKU - Fixable", ["sku_to_fill", "variant_id", "inventory_item_id", "product_id"], {"A": 22, "B": 18, "C": 20, "D": 18},
          ((None, r["vid"], r["iid"], r["pid"]) for r in fix))
    sheet(wb, "Blank SKU - System", ["variant_id", "inventory_item_id", "product_id"], {"A": 18, "B": 20, "C": 18},
          ((r["vid"], r["iid"], r["pid"]) for r in system))
    wb.save(path)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="Domestic website")
    ap.add_argument("--store-line", default=None)
    ap.add_argument("--out", default="out/active_variants_clean_India.xlsx")
    ap.add_argument("--jsonl", default=None, help="reuse an already-downloaded bulk file instead of running a new export")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    jsonl = a.jsonl
    if not jsonl:
        if not TOKEN: sys.exit("SHOPIFY_ACCESS_TOKEN missing")
        jsonl = os.path.join(os.path.dirname(a.out) or ".", "variants_bulk.jsonl")
        try:
            objects = run_bulk(jsonl)
            print("bulk objectCount", objects)
        except RuntimeError as e:
            if "ACCESS_DENIED" not in str(e): raise
            print("bulk operations not allowed for this token; paging instead", flush=True)
            print("paged variants", run_paged(jsonl))
    rows, statuses = load(jsonl)
    all_rows = sum(statuses.values())
    clean, dup, fix, system = split(rows)
    assert len(clean) + len(dup) + len(fix) + len(system) == len(rows)
    run_ist = datetime.utcnow() + timedelta(hours=5, minutes=30)
    store_line = a.store_line or f"Shop Mulmul India ({STORE} / shopmulmul.com)"
    build(a.out, a.label, store_line, run_ist, clean, dup, fix, system, len(rows), all_rows)
    summary = dict(store=STORE, all_variants=all_rows, by_product_status=dict(statuses), active_variants=len(rows),
                   clean_master=len(clean), duplicate_skus=len(dup), blank_fixable=len(fix), blank_system=len(system),
                   duplicate_same_product=sum(1 for r in dup if r["scope"].startswith("SAME")), file=a.out)
    with open(os.path.splitext(a.out)[0] + "_summary.json", "w") as f: json.dump(summary, f, indent=2)
    print(json.dumps(summary, indent=2))

if __name__ == "__main__":
    main()
