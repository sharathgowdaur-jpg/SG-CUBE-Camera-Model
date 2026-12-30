import pytest

from assistive.vision_engine import _safe_arithmetic


def test_safe_arithmetic_preserves_supported_calculations():
    assert _safe_arithmetic("10+20*3") == 70
    assert _safe_arithmetic("(25*18)") == 450
    assert _safe_arithmetic("2**10") == 1024


@pytest.mark.parametrize(
    "expression",
    [
        "2**1000",
        "1/0",
        "10**101",
        "1+2+3+4+5+6+7+8+9+10+11+12+13+14+15+16+17+18+19+20+21+22+23+24+25+26+27+28+29+30+31+32",
        "__import__('os').system('whoami')",
    ],
)
def test_safe_arithmetic_rejects_unsafe_or_unbounded_expressions(expression):
    with pytest.raises((ValueError, SyntaxError, ZeroDivisionError)):
        _safe_arithmetic(expression)

