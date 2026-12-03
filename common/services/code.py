"""Server-owned formats. Register another purpose here to share the generation API."""
import string
from dataclasses import dataclass
from secrets import choice

from django.apps import apps
from django.db.models.functions import Lower, Trim
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from account.permissions import has_role_permissions


@dataclass(frozen=True)
class CodeFormat:
    model: str
    field: str
    alphabet: str
    length: int
    normalize: bool = False
    role_permissions_only: bool = True


FORMATS = {
    'coupon': CodeFormat('sale.Coupon', 'code', 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789', 10),
    'gift_card': CodeFormat('sale.GiftCard', 'card_no', string.digits, 16),
    'product_sku': CodeFormat(
        'inventory.Product', 'sku', string.digits, 8, normalize=True, role_permissions_only=False,
    ),
}


def generate_code(purpose):
    spec = FORMATS[purpose]
    model = apps.get_model(spec.model)
    records = model.objects.all()
    field = spec.field
    if spec.normalize:
        records = records.alias(normalized_code=Lower(Trim(field)))
        field = 'normalized_code'
    for _ in range(20):
        code = ''.join(choice(spec.alphabet) for _ in range(spec.length))
        if not records.filter(**{field: code.lower() if spec.normalize else code}).exists():
            return code
    raise ValidationError('Could not generate an available code. Try again.')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_code_api(request):
    purpose = request.data.get('purpose')
    if not isinstance(purpose, str) or purpose not in FORMATS:
        raise ValidationError({'purpose': 'Choose a registered code format.'})
    spec = FORMATS[purpose]
    model = apps.get_model(spec.model)._meta
    permission = f'{model.app_label}.add_{model.model_name}'
    permissions = (permission,)
    allowed = (has_role_permissions(request.user, permissions) if spec.role_permissions_only
               else request.user.has_perms(permissions))
    if not allowed:
        raise PermissionDenied()
    return Response({'code': generate_code(purpose)}, headers={'Cache-Control': 'no-store'})

