"""Regression coverage for the text and vision price-terms extraction prompts."""

from mcp_server.price_sqm import PRICE_DATA_PROMPT, _VISION_PRICE_DATA_PROMPT


def test_both_price_prompts_preserve_every_price_option_and_exact_terms():
    for prompt in (PRICE_DATA_PROMPT, _VISION_PRICE_DATA_PROMPT):
        assert '"price_options"' in prompt
        assert '"amount": number' in prompt
        assert '"kind": "list|promotion|financing|cash|struck|other"' in prompt
        assert '"condition_quote": "exact printed condition"' in prompt
        assert '"valid_until": "YYYY-MM-DD" or null' in prompt
        assert "every" in prompt.lower()
        assert "conditional financing" in prompt
        assert "cash" in prompt
        assert "Struck-through prices are historical only" in prompt
        assert "otherwise price is null" in prompt
        assert "Never use a struck-through/historical amount" in prompt
        assert "discounts" in prompt


def test_prompts_use_explicit_current_offer_but_do_not_choose_between_plans():
    for prompt in (PRICE_DATA_PROMPT, _VISION_PRICE_DATA_PROMPT):
        normalized = " ".join(prompt.split())
        assert "clearly advertised current offer replaces a struck-through price" in normalized
        assert "Do not infer which plan is preferred or choose" in normalized
