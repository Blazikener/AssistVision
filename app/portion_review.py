"""Food-by-food quantities for reviewed captures."""
from meal_catalog import number


def quantities(form, count, estimate):
    fields = [form.getlist(key) or [""] * count for key in ("served_weight", "remaining_weight", "grams")]
    if any(len(values) != count for values in fields):
        raise ValueError("Enter quantities separately for each food.")
    image_estimate = form.get("use_image_portion") == "yes"
    if image_estimate and (count != 1 or estimate.get("status") != "estimated"):
        raise ValueError("An image estimate is available only for one food with a usable photo pair.")
    result = []
    for raw_served, raw_left, raw_eaten in zip(*fields):
        served = number(raw_served, "Served weight")
        left = number(raw_left, "Remaining weight")
        eaten = number(raw_eaten, "Consumed weight")
        if served is not None and left is not None and left > served:
            raise ValueError("Remaining weight exceeds served weight. Include any additional servings.")
        method = "manual"
        if image_estimate:
            if served is None or left is not None or eaten is not None:
                raise ValueError("To use the image estimate, enter served weight and leave remaining and consumed weights blank.")
            eaten = round(served * (1 - estimate["remaining_pct"] / 100), 3)
            left = round(served - eaten, 3)
            method = "image estimate"
        elif eaten is None and served is not None and left is not None:
            eaten, method = round(served - left, 6), "weighed difference"
        if eaten is None:
            raise ValueError("Enter consumed weight or supply both measured weights for each food.")
        if served is not None and eaten > served - (left or 0) + 1e-6:
            raise ValueError("Consumed weight exceeds what was removed. Check weights and include any additional servings.")
        result.append({"served_g": served, "remaining_g": left, "consumed_g": eaten, "method": method})
    return result
