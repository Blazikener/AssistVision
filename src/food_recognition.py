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
    # A single view always keeps its top label under the existing fallback rule.
    if not review:
        ranked = [index for index in ranked if index == first or scores[index] >= food_id.THRESHOLD]
    return [{"name": names[index], "score": round(float(scores[index]), 3)}
            for index in ranked[:3]], review
