from django import template

from OCRfeature.extractors import SUPPORTED_EXTENSIONS

register = template.Library()


@register.simple_tag
def supported_extensions() -> str:
    """Value for the "accept" attribute of a file input."""
    return ",".join(SUPPORTED_EXTENSIONS)
