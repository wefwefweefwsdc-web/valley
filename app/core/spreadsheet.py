def csv_safe(value) -> str:
    """Stop spreadsheet apps from running names like "=HYPERLINK(...)" as formulas."""
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
