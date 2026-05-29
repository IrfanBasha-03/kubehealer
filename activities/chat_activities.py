import json
import os

from openai import OpenAI
from kubernetes import client, config
from temporalio import activity
from temporalio.exceptions import ApplicationError

from models import ClaudeRequest, ClaudeResponse


def _init_k8s():
    """Initialize Kubernetes client. Tries in-cluster first, falls back to kubeconfig."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        try:
            config.load_kube_config()
        except config.ConfigException:
            raise RuntimeError(
                "No Kubernetes cluster found. "
                "Run ./setup.sh first, or set KUBECONFIG."
            )
    return client.CoreV1Api()


v1 = _init_k8s()


def _get_groq_client() -> OpenAI:
    """Create an OpenAI client pointed at Groq's API."""
    return OpenAI(
        api_key=os.environ.get("GROQ_API_KEY"),
        base_url="https://api.groq.com/openai/v1",
    )


def _convert_tools_to_openai_format(tools: list) -> list:
    """Convert Anthropic-style tool definitions to OpenAI function calling format."""
    openai_tools = []
    for tool in tools:
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
            },
        })
    return openai_tools


def _convert_messages_to_openai_format(messages: list) -> list:
    """Convert Anthropic-style messages to OpenAI chat format.

    Handles:
    - Simple text messages (string content)
    - Content block arrays (Anthropic format with text/tool_use/tool_result blocks)
    """
    openai_messages = []

    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        # Simple string content
        if isinstance(content, str):
            openai_messages.append({"role": role, "content": content})
            continue

        # Content is a list of blocks
        if isinstance(content, list):
            if role == "assistant":
                # Assistant messages may contain text and tool_use blocks
                text_parts = []
                tool_calls = []

                for block in content:
                    if block.get("type") == "text":
                        text_parts.append(block["text"])
                    elif block.get("type") == "tool_use":
                        tool_calls.append({
                            "id": block["id"],
                            "type": "function",
                            "function": {
                                "name": block["name"],
                                "arguments": json.dumps(block["input"]),
                            },
                        })

                assistant_msg = {"role": "assistant"}
                if text_parts:
                    assistant_msg["content"] = "\n".join(text_parts)
                else:
                    assistant_msg["content"] = None
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                openai_messages.append(assistant_msg)

            elif role == "user":
                # User messages may contain tool_result blocks or text
                for block in content:
                    if block.get("type") == "tool_result":
                        openai_messages.append({
                            "role": "tool",
                            "tool_call_id": block["tool_use_id"],
                            "content": block["content"] if isinstance(block["content"], str) else json.dumps(block["content"]),
                        })
                    elif block.get("type") == "text":
                        openai_messages.append({"role": "user", "content": block["text"]})
                    elif isinstance(block, str):
                        openai_messages.append({"role": "user", "content": block})

    return openai_messages


def _convert_response_to_anthropic_format(response) -> ClaudeResponse:
    """Convert OpenAI response to Anthropic-style ClaudeResponse for compatibility."""
    choice = response.choices[0]
    message = choice.message
    content_blocks = []

    # Add text content if present
    if message.content:
        content_blocks.append({"type": "text", "text": message.content})

    # Add tool calls if present
    has_tool_calls = False
    if message.tool_calls:
        has_tool_calls = True
        for tool_call in message.tool_calls:
            try:
                arguments = json.loads(tool_call.function.arguments)
            except (json.JSONDecodeError, TypeError):
                arguments = {}
            content_blocks.append({
                "type": "tool_use",
                "id": tool_call.id,
                "name": tool_call.function.name,
                "input": arguments,
            })

    # Ensure we always have at least one content block
    if not content_blocks:
        content_blocks.append({"type": "text", "text": ""})

    # Map stop reason — Groq/OpenAI uses "tool_calls", workflow expects "tool_use"
    stop_reason = "end_turn"
    if has_tool_calls or choice.finish_reason in ("tool_calls", "function_call"):
        stop_reason = "tool_use"
    elif choice.finish_reason == "stop":
        stop_reason = "end_turn"
    elif choice.finish_reason == "length":
        stop_reason = "max_tokens"

    return ClaudeResponse(stop_reason=stop_reason, content=content_blocks)


# ── Groq API activity ───────────────────────────────────────


@activity.defn
async def call_claude(request: ClaudeRequest) -> ClaudeResponse:
    """Call the Groq API (OpenAI-compatible). Returns serializable response."""
    activity.logger.info(f"Calling Groq ({len(request.messages)} messages, {len(request.tools)} tools)")

    client = _get_groq_client()

    # Convert formats
    openai_messages = [{"role": "system", "content": request.system_prompt}]
    openai_messages.extend(_convert_messages_to_openai_format(request.messages))
    openai_tools = _convert_tools_to_openai_format(request.tools)

    try:
        kwargs = {
            "model": "llama-3.3-70b-versatile",
            "max_tokens": 4096,
            "messages": openai_messages,
            "temperature": 0.1,
        }
        if openai_tools:
            kwargs["tools"] = openai_tools
            kwargs["tool_choice"] = "auto"

        response = client.chat.completions.create(**kwargs)
    except Exception as e:
        error_msg = str(e)
        if "401" in error_msg or "auth" in error_msg.lower():
            raise ApplicationError(f"Groq auth failed: {e}", non_retryable=True)
        elif "429" in error_msg or "rate" in error_msg.lower():
            raise ApplicationError(f"Groq rate limit: {e}")
        elif "tool_use_failed" in error_msg or "Failed to call a function" in error_msg:
            # Groq model failed to generate valid tool call — retryable
            raise ApplicationError(f"Groq tool call generation failed (will retry): {e}")
        elif "500" in error_msg or "502" in error_msg or "503" in error_msg:
            raise ApplicationError(f"Groq server error: {e}")
        raise ApplicationError(f"Groq API error: {e}", non_retryable=True)

    result = _convert_response_to_anthropic_format(response)
    activity.logger.info(f"Response: stop_reason={result.stop_reason}, {len(result.content)} blocks")
    return result


# ── Kubernetes read activities ─────────────────────────────────


@activity.defn
async def list_pods_activity(namespace: str) -> str:
    """List all pods in a namespace with status, readiness, and restart count."""
    activity.logger.info(f"Listing pods in namespace '{namespace}'")
    pods = v1.list_namespaced_pod(namespace=namespace)

    lines = [f"{'NAME':<50} {'STATUS':<25} {'READY':<8} {'RESTARTS'}"]
    lines.append("-" * 95)

    for pod in pods.items:
        name = pod.metadata.name
        phase = pod.status.phase or "Unknown"
        ready = "0/0"
        restarts = 0

        if pod.status.container_statuses:
            total = len(pod.status.container_statuses)
            ready_count = sum(1 for cs in pod.status.container_statuses if cs.ready)
            ready = f"{ready_count}/{total}"
            restarts = sum(cs.restart_count for cs in pod.status.container_statuses)

            for cs in pod.status.container_statuses:
                if cs.state and cs.state.waiting and cs.state.waiting.reason:
                    phase = cs.state.waiting.reason
                    break
                if cs.state and cs.state.terminated and cs.state.terminated.reason:
                    phase = cs.state.terminated.reason
                    break

        lines.append(f"{name:<50} {phase:<25} {ready:<8} {restarts}")

    return "\n".join(lines)


@activity.defn
async def get_pod_details_activity(pod_name: str, namespace: str) -> str:
    """Get detailed info about a specific pod."""
    activity.logger.info(f"Getting details for pod '{pod_name}'")
    pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)

    lines = [f"Pod: {pod_name}", f"Namespace: {namespace}", f"Phase: {pod.status.phase}"]

    if pod.status.container_statuses:
        for cs in pod.status.container_statuses:
            lines.append(f"\nContainer: {cs.name}")
            lines.append(f"  Image: {cs.image}")
            lines.append(f"  Ready: {cs.ready}")
            lines.append(f"  Restart Count: {cs.restart_count}")
            if cs.state:
                if cs.state.waiting:
                    lines.append(f"  State: Waiting — {cs.state.waiting.reason}: {cs.state.waiting.message}")
                elif cs.state.terminated:
                    lines.append(f"  State: Terminated — {cs.state.terminated.reason}")
                elif cs.state.running:
                    lines.append("  State: Running")

    if pod.status.conditions:
        lines.append("\nConditions:")
        for cond in pod.status.conditions:
            lines.append(f"  {cond.type}: {cond.status} — {cond.message or ''}")

    for container in pod.spec.containers:
        if container.resources and container.resources.limits:
            lines.append(f"\nResource Limits ({container.name}):")
            for k, val in container.resources.limits.items():
                lines.append(f"  {k}: {val}")

    return "\n".join(lines)


@activity.defn
async def get_pod_logs_activity(pod_name: str, namespace: str, tail_lines: int) -> str:
    """Get recent log output from a pod."""
    activity.logger.info(f"Getting logs for pod '{pod_name}' (tail={tail_lines})")
    try:
        logs = v1.read_namespaced_pod_log(name=pod_name, namespace=namespace, tail_lines=tail_lines)
        return logs if logs else "(no log output)"
    except Exception as e:
        return f"Could not get logs: {e}"


@activity.defn
async def get_pod_events_activity(pod_name: str, namespace: str) -> str:
    """Get Kubernetes events for a pod."""
    activity.logger.info(f"Getting events for pod '{pod_name}'")
    events = v1.list_namespaced_event(
        namespace=namespace,
        field_selector=f"involvedObject.name={pod_name},involvedObject.kind=Pod",
    )
    if not events.items:
        return f"No events found for pod '{pod_name}'."

    lines = []
    for event in events.items[-15:]:
        lines.append(f"[{event.type:<8}] {event.reason:<25} {event.message}")
    return "\n".join(lines)
