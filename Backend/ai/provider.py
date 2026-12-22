"""Translate upstream failures into the public /ai/ response contract."""
import logging
import os

from django.conf import settings
import httpx
from openai import APIResponseValidationError, APITimeoutError, OpenAI
from rest_framework.response import Response


logger = logging.getLogger(__name__)


def build_client():
    gateway_key = os.getenv("GMS_KEY")
    key = gateway_key or os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", None)
    if not key:
        return None
    options = {}
    if gateway_key:
        options["base_url"] = os.getenv("GMS_BASE_URL", "https://gms.ssafy.io/gmsapi/api.openai.com/v1")
    # The camera UI waits 10 s. These are per-operation limits, not a total deadline.
    return OpenAI(
        api_key=key, **options, max_retries=0,
        timeout=httpx.Timeout(connect=2, read=7, write=3, pool=1),
    )


def failure(status, code, message):
    if status >= 500 or status == 429:
        # Never include the exception, user input, or upstream response body.
        logger.warning("AI request failed code=%s status=%d", code, status)
    return Response({"error": message, "code": code}, status=status)


def handle_ai_error(exc, fallback_message):
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, (APITimeoutError, httpx.TimeoutException)) or status in (408, 504):
        return failure(504, "AI_TIMEOUT", "The AI service timed out.")
    if isinstance(exc, APIResponseValidationError):
        return invalid_response()

    # Keep the legacy exact-token case, never search arbitrary exception text.
    quota = "insufficient_quota"
    quota_exceeded = (
        getattr(exc, "code", None) == quota
        or getattr(exc, "type", None) == quota
        or exc.args == (quota,)
    )
    if status in (None, 400, 429) and quota_exceeded:
        return failure(429, "AI_QUOTA_EXCEEDED", "AI quota exceeded.")
    if status == 429:
        return failure(429, "AI_RATE_LIMITED", "Too many requests. Please try again later.")
    return failure(503, "AI_UNAVAILABLE", fallback_message)


def invalid_response():
    return failure(502, "AI_INVALID_RESPONSE", "The AI service returned no usable response.")


def text_response(key, value):
    if not isinstance(value, str) or not value.strip():
        return invalid_response()
    return Response({key: value})


def image_response(response):
    # output_text traverses nested content and may fail on an invalid 2xx body.
    if getattr(response, "status", None) in ("failed", "incomplete", "cancelled"):
        return invalid_response()
    try:
        return text_response("result", response.output_text)
    except (AttributeError, TypeError):
        return invalid_response()


def chat_response(key, completion):
    choices = getattr(completion, "choices", None)
    if not isinstance(choices, list) or not choices:
        return invalid_response()
    message = getattr(choices[0], "message", None)
    return text_response(key, getattr(message, "content", None))
