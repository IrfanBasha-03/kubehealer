import json
import os
import re

from openai import OpenAI
from temporalio import activity
from temporalio.exceptions import ApplicationError

from models import Diagnosis

SYSTEM_PROMPT = """You are a Kubernetes SRE expert. You receive pod diagnostic info and must identify the root cause and suggest a fix.

Respond ONLY with valid JSON, no markdown, no explanation outside the JSON:
{
  "pod_name": "the pod name from the input",
  "root_cause": "brief root cause",
  "severity": "low or medium or high",
  "action": "one of: restart_pod, fix_image, patch_resources, skip",
  "explanation": "one sentence a human would understand",
  "fix_details": {}
}

Rules for fix_details:
- If action is "fix_image": include {"image": "corrected-image:tag"}
- If action is "patch_resources": include {"memory": "128Mi"} or appropriate limit
- If action is "restart_pod" or "skip": empty {}

Common patterns:
- "latestt" is a typo for "latest"
- OOMKilled means memory limit is too low, suggest 128Mi or 256Mi
- Missing ConfigMap cannot be auto-fixed, use action "skip"
"""

VALID_ACTIONS = {"restart_pod", "fix_image", "patch_resources", "skip"}


def _get_groq_client() -> OpenAI:
    """Create an OpenAI client pointed at Groq's API."""
    return OpenAI(
        api_key=os.environ.get("GROQ_API_KEY"),
        base_url="https://api.groq.com/openai/v1",
    )


def _parse_json_response(text: str) -> dict:
    """Parse JSON from the LLM response, stripping markdown fences if present."""
    cleaned = re.sub(r"```(?:json|JSON)?\s*", "", text)
    cleaned = re.sub(r"```\s*$", "", cleaned, flags=re.MULTILINE)
    cleaned = cleaned.strip()
    return json.loads(cleaned)


@activity.defn
async def diagnose_pod(pod_details: str) -> Diagnosis:
    activity.logger.info("Asking Groq LLM to diagnose pod")

    client = _get_groq_client()

    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            max_tokens=1024,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": pod_details},
            ],
            temperature=0.1,
        )
    except Exception as e:
        error_msg = str(e)
        if "401" in error_msg or "auth" in error_msg.lower():
            raise ApplicationError(
                f"Groq auth failed: {e}",
                non_retryable=True,
            )
        elif "429" in error_msg or "rate" in error_msg.lower():
            raise ApplicationError(f"Groq rate limit: {e}")
        elif "500" in error_msg or "502" in error_msg or "503" in error_msg:
            raise ApplicationError(f"Groq server error: {e}")
        raise ApplicationError(
            f"Groq API error: {e}",
            non_retryable=True,
        )

    if not response.choices:
        raise ApplicationError("Groq returned empty response for diagnosis")

    raw_text = response.choices[0].message.content

    if not raw_text:
        raise ApplicationError("Groq returned empty content for diagnosis")

    try:
        data = _parse_json_response(raw_text)
    except (json.JSONDecodeError, ValueError) as e:
        raise ApplicationError(f"Failed to parse LLM diagnosis JSON: {e}")

    # Validate action is in known set
    action = data.get("action", "skip")
    if action not in VALID_ACTIONS:
        activity.logger.warning(f"LLM returned unknown action '{action}', defaulting to 'skip'")
        action = "skip"

    diagnosis = Diagnosis(
        pod_name=data["pod_name"],
        root_cause=data["root_cause"],
        severity=data["severity"],
        action=action,
        explanation=data["explanation"],
        fix_details=data.get("fix_details", {}),
    )

    activity.logger.info(f"Diagnosis: [{diagnosis.severity.upper()}] {diagnosis.root_cause}")
    activity.logger.info(f"Action: {diagnosis.action} — {diagnosis.explanation}")
    return diagnosis
