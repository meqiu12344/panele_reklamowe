from django import template

register = template.Library()


@register.filter
def pl_plural(count, forms):
    """
    Polska odmiana rzeczownika po liczebniku.
    Użycie: {{ n|pl_plural:"stoisko,stoiska,stoisk" }} → "1 stoisko", "3 stoiska", "5 stoisk", "22 stoiska".
    """
    try:
        n = int(count)
    except (TypeError, ValueError):
        return f"{count} {forms.split(',')[-1]}"
    one, few, many = (f.strip() for f in forms.split(','))
    if n == 1:
        word = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = few
    else:
        word = many
    return f"{n} {word}"
