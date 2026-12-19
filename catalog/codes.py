import re
from django.db import transaction
from .models import CodeSequence, ProductCode

CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9._/-]{0,63}$")

def validate_code(value):
    code = "".join(value.split()).upper()
    if not CODE_PATTERN.fullmatch(code):
        raise ValueError("Codes must start with a letter or number and may contain letters, numbers, hyphens, periods, underscores, or slashes (maximum 64 characters).")
    return code

def compressed_name(name):
    """Use word initials and preserve alphanumeric model/measurement tokens."""
    tokens = re.findall(r"[A-Za-z0-9]+", name.upper())
    return "".join(token if re.search(r"\d", token) else token[0] for token in tokens)[:36] or "ITEM"

def generate_code(organization, category, name):
    prefix = f"{category.code_prefix}{compressed_name(name)}"
    with transaction.atomic():
        sequence, _ = CodeSequence.objects.get_or_create(organization=organization, prefix=prefix)
        sequence = CodeSequence.objects.select_for_update().get(pk=sequence.pk)
        number = sequence.next_number
        sequence.next_number += 1
        sequence.save(update_fields=("next_number",))
        candidate = f"{prefix}{number:02d}"
        while ProductCode.objects.filter(organization=organization, code=candidate).exists():
            number += 1
            candidate = f"{prefix}{number:02d}"
        if number >= sequence.next_number:
            sequence.next_number = number + 1
            sequence.save(update_fields=("next_number",))
        return candidate
