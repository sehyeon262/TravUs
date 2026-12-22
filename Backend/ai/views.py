import base64
import mimetypes
import os
from collections.abc import Mapping
from tempfile import NamedTemporaryFile

from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny

from .image_upload import ImageUploadError, validated_image
from .provider import (
    build_client, chat_response, failure, handle_ai_error, image_response, text_response,
)

chat_client = build_client()
audio_client = chat_client


def unavailable():
    return failure(503, "AI_UNAVAILABLE", "AI service unavailable.")


@api_view(['POST'])
@permission_classes([AllowAny])
@authentication_classes([])
def analyze_image(request):
    try:
        image_bytes, content_type = validated_image(request.FILES.get('image'))
    except ImageUploadError as exc:
        return failure(exc.status_code, "AI_INVALID_INPUT", str(exc))

    if chat_client is None:
        return unavailable()
    image_base64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{content_type};base64,{image_base64}"

    try:
        response = chat_client.responses.create(
            model="gpt-4.1-mini",
            input=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "사진 속 여행지를 한국어로 간단히 설명해줘."},
                        {"type": "input_image", "image_url": data_url}
                    ]
                }
            ]
        )
    except Exception as e:
        return handle_ai_error(e, "Image analysis failed.")
    return image_response(response)


@api_view(['POST'])
@permission_classes([AllowAny])
@authentication_classes([])
def chat_ai(request):
    data = request.data if isinstance(request.data, Mapping) else {}
    question = data.get('question')
    travel_name = data.get('travel_name', 'this place')
    if not isinstance(question, str) or not question.strip():
        return failure(400, "AI_INVALID_INPUT", "question is required.")
    if not isinstance(travel_name, str):
        return failure(400, "AI_INVALID_INPUT", "travel_name must be a string.")
    if chat_client is None:
        return unavailable()

    try:
        completion = chat_client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[
                {
                    "role": "system",
                    "content": "너는 여행 안내원이야. 한국어로 간결하게 답변해라."
                },
                {
                    "role": "user",
                    "content": f"여행지: {travel_name}\n질문: {question}"
                }
            ],
            temperature=0.7,
            max_tokens=400
        )
    except Exception as e:
        return handle_ai_error(e, "AI response failed.")
    return chat_response("answer", completion)


@api_view(['POST'])
@permission_classes([AllowAny])
@authentication_classes([])
def transcribe_audio(request):
    audio = request.FILES.get('audio')
    if not audio or not audio.size:
        return failure(400, "AI_INVALID_INPUT", "audio is required.")

    # Basic validation: allow common audio; be lenient for browser-recorded webm/opus
    content_type = audio.content_type or mimetypes.guess_type(audio.name)[0]
    if content_type and not content_type.startswith('audio/'):
        return failure(400, "AI_INVALID_INPUT", "Unsupported audio format.")
    if audio_client is None:
        return unavailable()

    # Use file extension to help OpenAI detect format
    guessed_ext = mimetypes.guess_extension(content_type or '') or ''
    original_ext = '.' + audio.name.split('.')[-1] if '.' in audio.name else ''
    suffix = original_ext or guessed_ext or '.webm'

    tmp_path = None
    try:
        with NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            for chunk in audio.chunks():
                tmp.write(chunk)
            tmp.flush()

        with open(tmp_path, "rb") as f:
            try:
                transcript = audio_client.audio.transcriptions.create(
                    model="whisper-1", file=f, language="ko"
                )
            except Exception as e:
                return handle_ai_error(e, "Audio transcription failed.")
        return text_response("text", getattr(transcript, "text", None))
    except OSError:
        return failure(500, "AI_INTERNAL_ERROR", "Audio processing failed.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


@api_view(['POST'])
@permission_classes([AllowAny])
@authentication_classes([])
def generate_spot_description(request):
    """
    여행지 이름과 주소를 받아 AI로 4줄 정도의 설명을 생성합니다.
    """
    data = request.data if isinstance(request.data, Mapping) else {}
    spot_name = data.get('spot_name')
    address = data.get('address', '')

    if not isinstance(spot_name, str) or not spot_name.strip():
        return failure(400, "AI_INVALID_INPUT", "spot_name is required.")
    if not isinstance(address, str):
        return failure(400, "AI_INVALID_INPUT", "address must be a string.")
    if chat_client is None:
        return unavailable()

    try:
        completion = chat_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": "너는 여행지 정보를 제공하는 전문가야. 주어진 여행지에 대해 간결하고 매력적인 설명을 한국어로 4줄 이내로 작성해줘. 여행지의 특징, 볼거리, 분위기를 포함해서 설명해줘."
                },
                {
                    "role": "user",
                    "content": f"여행지: {spot_name}\n주소: {address}\n\n이 여행지에 대해 4줄 정도로 설명해줘."
                }
            ],
            temperature=0.7,
            max_tokens=300
        )
    except Exception as e:
        return handle_ai_error(e, "Description generation failed.")
    return chat_response("description", completion)
