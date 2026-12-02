import uuid


def generate_document_number(prefix):
    return f'{prefix}-{uuid.uuid4().hex.upper()}'
