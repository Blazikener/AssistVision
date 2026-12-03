"""Whole-image SigLIP recognition and the frozen confirmation rule."""
import numpy as np

import food_id

MIN_SCORE = 0.10
MIN_MARGIN = 0.05


def identify_whole(image, names, *, on_embedding=None):
    if not names:
        raise ValueError("food list is empty")
    options = {"on_embedding": on_embedding} if on_embedding is not None else {}
    scores = food_id.scores([food_id._image(image)], names, **options)[0]
    ranked = np.argsort(-scores, kind="stable")
    first = ranked[0]
    margin = float(scores[first] - scores[ranked[1]]) if len(ranked) > 1 else float(scores[first])
    review = float(scores[first]) < MIN_SCORE or margin < MIN_MARGIN
    # A portrait capture often includes the table above and below the plate.
    # Compare a central food crop and the whole frame before accepting a mixed dish.
    photo = food_id._image(image)
    w, h = photo.size
    if (review or scores[first] < 0.5) and w >= 224 and h >= 1.5 * w and "rice" in names:
        sides = [s for s in ("dal", "kootu", "sambar", "rasam", "mixed vegetable curry", "fish curry", "chicken curry") if s in names]
        if sides:
            candidates = [*names, *("white rice with " + s for s in sides)]
            focused = photo.crop((0, round(h * 0.26), w, round(h * 0.83)))
            full, crop = food_id.scores([photo, focused], candidates)
            best, second = np.argsort(-crop, kind="stable")[:2]
            if best >= len(names) and crop[best] >= .70 and full[best] >= .60 and crop[best] - crop[second] >= .08:
                return [{"name": name, "score": None} for name in ("rice", sides[best - len(names)])], False
            if full[len(names):].max() > scores[first]:
                review = True
    # A single view always keeps its top label under the existing fallback rule.
    if not review:
        ranked = [index for index in ranked if index == first or scores[index] >= food_id.THRESHOLD]
    return [{"name": names[index], "score": round(float(scores[index]), 3)}
            for index in ranked[:3]], review
