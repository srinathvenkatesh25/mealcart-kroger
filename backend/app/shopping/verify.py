"""The cart report, built from what was sent to the Kroger cart.

Kroger's public cart API can't be read back, so "in the cart" here means "sent in a successful add": the
report says so, and the user checks the cart on kroger.com before checking out.
"""

from dataclasses import dataclass

from app.models import CartLine, CartReport, CoverageRow, GroceryItem
from app.shopping.kroger import CART_URL

# Pack-size rounding: a 2 lb bag for 0.9 kg needed is fine, 1% short is not worth failing.
COVERAGE_SLACK = 0.98


@dataclass
class Sent:
    product_name: str
    size: str
    pack_grams: float
    packs: int
    unit_price: float
    substituted_for: str | None = None


def build_report(items: list[GroceryItem], sent: dict[str, Sent], store: str, budget: float | None,
                 notes: list[str], buy_elsewhere: list[str] | None = None,
                 skipped: set[str] | None = None) -> tuple[CartReport, bool]:
    """`items` are the grocery items to buy at the store; `sent` maps item → what was added for it.

    Returns the report and whether every item was sent with enough grams. Items skipped because they were
    already sent earlier count as covered: they are in the cart from that earlier send.
    """
    lines, coverage = [], []
    skipped = skipped or set()
    for item in items:
        s = sent.get(item.name)
        grams = s.packs * s.pack_grams if s else 0.0
        covered = (s is not None and (grams >= item.total_grams * COVERAGE_SLACK or not s.pack_grams)) \
            or item.name in skipped
        coverage.append(CoverageRow(item=item.name, grams_needed=item.total_grams, grams_in_cart=round(grams, 1),
                                    covered=covered, store=store if s or item.name in skipped else ""))
        if s:
            lines.append(CartLine(product_name=s.product_name, pack_size=s.size, pack_grams=s.pack_grams,
                                  packs=s.packs, unit_price_usd=round(s.unit_price, 2),
                                  line_total_usd=round(s.unit_price * s.packs, 2), grocery_item=item.name,
                                  substituted_for=s.substituted_for, store=store))
    subtotal = round(sum(line.line_total_usd for line in lines), 2)
    over = round(subtotal - budget, 2) if budget is not None and subtotal > budget else None
    report = CartReport(store=store, stores=[store], subtotals={store: subtotal}, lines=lines, coverage=coverage,
                        subtotal_usd=subtotal, over_budget_by_usd=over, notes=notes,
                        buy_elsewhere=list(buy_elsewhere or []), cart_url=CART_URL)
    return report, all(c.covered for c in coverage)
