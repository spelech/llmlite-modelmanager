from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.aliases import build_model_group_aliases
from app.capabilities import extract_capabilities
from app.vertex import fetch_vertex_billing_skus, verify_and_cache_vertex_models


def test_decision_model_capabilities():
    caps = extract_capabilities("", "gemini-decision-2", ["decide"])
    assert caps["text_in"] is True
    assert caps["image_in"] is True
    assert caps["audio_in"] is True
    assert caps["video_in"] is True
    assert caps["pdf_in"] is True
    assert caps["text_out"] is False
    assert caps["image_out"] is False
    assert caps["function_calling"] is False
    assert caps["streaming"] is False


@pytest.mark.asyncio
async def test_fetch_vertex_billing_skus_parses_decision_multimodal():
    fake_skus = {
        "skus": [
            {
                "description": "Gemini Decision 2 Global Multimodal Input",
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "tieredRates": [
                                {"unitPrice": {"units": "0", "nanos": 100}}
                            ]
                        }
                    }
                ],
            },
            {
                "description": "Gemini Decision 2 Regional Multimodal Input",
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "tieredRates": [
                                {"unitPrice": {"units": "0", "nanos": 110}}
                            ]
                        }
                    }
                ],
            },
        ]
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = fake_skus

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with (
        patch("app.vertex.get_google_access_token", return_value="fake-token"),
        patch("app.vertex.httpx.AsyncClient", return_value=mock_client),
    ):
        pricing = await fetch_vertex_billing_skus()

    assert "gemini-decision-2" in pricing
    assert pricing["gemini-decision-2"]["prompt_1m"] == pytest.approx(0.10)
    assert pricing["gemini-decision-2"]["completion_1m"] == 0.0


@pytest.mark.asyncio
async def test_verify_and_cache_includes_decision_models(tmp_path):
    cache_file = tmp_path / "verified_models_cache.json"
    fake_billing = {
        "gemini-decision-2": {"prompt_1m": 0.10, "completion_1m": 0.0},
        "gemini-decision-3": {"prompt_1m": 0.12, "completion_1m": 0.0},
    }
    fake_publisher = []

    with (
        patch("app.vertex.fetch_vertex_publisher_models", new=AsyncMock(return_value=fake_publisher)),
        patch("app.vertex.fetch_vertex_billing_skus", new=AsyncMock(return_value=fake_billing)),
        patch("app.vertex.process_and_track_discovered_models", new=AsyncMock()),
        patch("app.vertex.CACHE_FILE", str(cache_file)),
    ):
        await verify_and_cache_vertex_models()

    import json
    cached = json.loads(cache_file.read_text())
    by_id = {m["id"]: m for m in cached["models"]}
    assert "vertex_ai/gemini-decision-2" in by_id
    assert "vertex_ai/gemini-decision-3" in by_id
    d2 = by_id["vertex_ai/gemini-decision-2"]
    assert d2["max_input_tokens"] == 262144
    assert d2["max_output_tokens"] == 0
    assert d2["pricing"]["prompt_1m"] == pytest.approx(0.10)
    assert d2["capabilities"]["image_in"] is True
    assert d2["capabilities"]["text_out"] is False


def test_decision_model_excluded_from_chat_aliases():
    model_list = [
        {
            "model_name": "gemini-decision-2",
            "litellm_params": {"model": "vertex_ai/gemini-decision-2"},
            "model_info": {"id": "vertex_ai/gemini-decision-2"},
        },
        {
            "model_name": "gemini-4-hydrogen",
            "litellm_params": {"model": "vertex_ai/gemini-4-hydrogen"},
            "model_info": {"id": "vertex_ai/gemini-4-hydrogen"},
        },
    ]
    aliases = build_model_group_aliases(model_list)
    assert aliases.get("fast") == "gemini-4-hydrogen"
    assert aliases.get("pro") == "gemini-4-hydrogen"


def test_media_and_speech_vertex_capabilities():
    veo = extract_capabilities("", "veo-3.1-generate-001")
    assert veo["video_out"] is True and veo["text_out"] is False

    lyria = extract_capabilities("", "lyria-3-pro-preview")
    assert lyria["audio_out"] is True and lyria["text_out"] is False

    chirp = extract_capabilities("", "chirp-3")
    assert chirp["audio_in"] is True and chirp["text_out"] is True

