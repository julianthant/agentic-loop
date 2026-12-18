def skips_review(kind, ui_review):
    return kind.casefold() == "ui" and not ui_review
