"""
Video analysis tool using TwelveLabs Pegasus 1.5 on Amazon Bedrock.

One InvokeModel call reads the video straight from S3: no API key, no index and
no polling. The video ID encodes the S3 location, so follow-up questions reuse the
same video without uploading it again.

Hardening: inputs are validated, the call has a timeout, and callers only ever see
generic error messages (details go to the logs as exception class names).
"""

import base64
import binascii
import json
import logging
import os
import re
from functools import lru_cache
from typing import Dict, Optional

import boto3
from botocore.config import Config
from strands import tool

logger = logging.getLogger(__name__)

REGION = os.environ.get("AWS_REGION", "us-east-1")
VIDEO_MODEL_ID = os.environ.get("VIDEO_MODEL_ID", "global.twelvelabs.pegasus-1-5-v1:0")
S3_BUCKET_OWNER = os.environ.get("S3_BUCKET_OWNER", "")  # account ID, required by s3Location

# Pegasus 1.5 limits: maxOutputTokens 512 to 98304, temperature 0 to 1.
MAX_OUTPUT_TOKENS = 2048
MAX_PROMPT_CHARS = 2000
DEFAULT_PROMPT = "Describe this video in detail: scenes, people, objects, on-screen text and speech."

# The runtime role's S3 grants limit which buckets Pegasus can read. Those grants include the CDK asset bucket
# (agent code zip), so the tool blocks it.
_CDK_ASSET_BUCKET = re.compile(r"^s3://cdk-[a-z0-9]+-assets-")
_S3_URI_PATTERN = re.compile(r"^s3://[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]/[^\s]{1,900}$")
_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{8,1400}$")

GENERIC_ERROR = "Video analysis had a technical issue. Tell the user you could not process the video right now."


def _error(message: str) -> Dict:
    return {"status": "error", "content": [{"text": message}]}


@lru_cache(maxsize=1)
def _bedrock():
    # The read timeout covers long videos; 2 attempts stay under the 600 s processor Lambda.
    return boto3.session.Session().client(
        "bedrock-runtime",
        region_name=REGION,
        config=Config(connect_timeout=10, read_timeout=240, retries={"max_attempts": 2, "mode": "standard"}),
    )


def video_id_for(s3_uri: str) -> str:
    """Opaque, reversible video ID (keeps the bucket name out of chat replies; not a secret)."""
    return base64.urlsafe_b64encode(s3_uri[len("s3://"):].encode()).decode().rstrip("=")


def resolve_s3_uri(video_path: Optional[str]) -> Optional[str]:
    """Return the S3 URI for an s3:// URI or a video ID, or None when invalid."""
    if not isinstance(video_path, str):
        return None
    if _S3_URI_PATTERN.match(video_path):
        return video_path
    if not _VIDEO_ID_PATTERN.match(video_path):
        return None
    try:
        uri = "s3://" + base64.urlsafe_b64decode(video_path + "=" * (-len(video_path) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    return uri if _S3_URI_PATTERN.match(uri) else None


@tool
def video_analysis(video_path: str, prompt: str = None, temperature: float = 0.2) -> Dict:
    """Analyze a video with TwelveLabs Pegasus 1.5 on Amazon Bedrock.

    Use it for a new video (pass its S3 URI) and for follow-up questions about a
    video shared earlier (pass the video_id this tool returned, from memory). Each call reads the whole
    video, so ask everything you need in one prompt.

    Args:
        video_path: S3 URI of a new video (s3://...) or the video_id of an earlier one.
        prompt: Question or instruction about the video. Defaults to a detailed description.
        temperature: Model temperature (0.0 to 1.0).

    Returns:
        Dict with the video_id and the model's answer.
    """
    if not S3_BUCKET_OWNER:
        logger.error("video_analysis_not_configured")
        return _error("Video analysis is not configured.")

    s3_uri = resolve_s3_uri(video_path)
    if s3_uri is None:
        return _error("video_path must be the S3 URI of a shared video or its video ID.")
    if _CDK_ASSET_BUCKET.match(s3_uri):
        logger.warning("video_analysis_blocked_bucket")
        return _error(GENERIC_ERROR)
    prompt = (prompt if isinstance(prompt, str) and prompt.strip() else DEFAULT_PROMPT)[:MAX_PROMPT_CHARS]
    try:
        temperature = min(1.0, max(0.0, float(temperature)))
    except (TypeError, ValueError):
        temperature = 0.2

    body = {
        "inputPrompt": prompt,
        "mediaSource": {"s3Location": {"uri": s3_uri, "bucketOwner": S3_BUCKET_OWNER}},
        "temperature": temperature,
        "maxOutputTokens": MAX_OUTPUT_TOKENS,
    }
    try:
        response = _bedrock().invoke_model(modelId=VIDEO_MODEL_ID, body=json.dumps(body))
        result = json.loads(response["body"].read())
    except Exception as exc:  # noqa: BLE001 - details stay in the logs, the model gets a generic message
        logger.error("video_analysis_failed", extra={"fields": {"error": type(exc).__name__}})
        return _error(GENERIC_ERROR)

    return {
        "status": "success",
        "content": [{
            "json": {
                "video_id": video_id_for(s3_uri),
                "response": result.get("message", ""),
                "truncated": result.get("stopReason") == "length",
            }
        }],
    }
