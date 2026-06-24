"""
ai_client.py — Unified AI client using Amazon Bedrock (Llama 3).
Drop-in replacement for the Cerebras/OpenAI calls used in tailor.py and main.py.
"""

import os
import json
import boto3
from dotenv import load_dotenv

load_dotenv()

_bedrock = boto3.client(
    "bedrock-runtime",
    region_name=os.getenv("AWS_REGION", "us-east-1"),
    aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
    aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
)

MODEL_ID = os.getenv("BEDROCK_MODEL_ID", "us.meta.llama3-3-70b-instruct-v1:0")


def chat_complete(system_prompt: str, user_prompt: str, max_tokens: int = 2500, temperature: float = 0) -> str:
    """
    Send a chat completion request to Bedrock using the Converse API.
    Returns the raw text response from the model.
    """
    messages = [
        {"role": "user", "content": [{"text": user_prompt}]},
    ]

    # Bedrock Converse API supports system prompt as a separate parameter
    kwargs = {
        "modelId": MODEL_ID,
        "messages": messages,
        "inferenceConfig": {
            "maxTokens": max_tokens,
            "temperature": temperature,
        },
    }

    # Add system prompt
    if system_prompt:
        kwargs["system"] = [{"text": system_prompt}]

    response = _bedrock.converse(**kwargs)

    # Extract text from response
    output = response.get("output", {})
    message = output.get("message", {})
    content_blocks = message.get("content", [])

    text_parts = []
    for block in content_blocks:
        if "text" in block:
            text_parts.append(block["text"])

    return "\n".join(text_parts).strip()
