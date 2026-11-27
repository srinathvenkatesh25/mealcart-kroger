from typing import TypedDict

from app.models import CartReport, GroceryList, MealPlan, MealSpec, ValidationResult
from app.shopping.inventory import StoreContext


class RunState(TypedDict, total=False):
    run_id: str
    spec: MealSpec
    warnings: list[str]
    meal_plan: MealPlan | None
    validation: ValidationResult | None
    repair_attempts: int
    grocery_list: GroceryList | None
    cart_report: CartReport | None
    swap_request: dict | None  # {day, slot, reason?, avoid?} from the approval step
    swap_failed: bool
    solve_days: list[str] | None  # after a swap, re-size only that day
    store: "StoreContext | None"    # what the user's Kroger store sells, for the planner and the checks
    error: str | None
