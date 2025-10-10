import json
import os
import uuid
import logging
from openai import AzureOpenAI
from azure.identity import DefaultAzureCredential
from azure.identity import get_bearer_token_provider

global ai_client

# Global map to store chat histories by chat_id
global chat_histories
chat_histories = {}

logger = logging.getLogger("azure_oai_proxy")
if not logger.handlers:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

def generate_chat_id():
    """Generate a unique chat_id."""
    return str(uuid.uuid4())

def init_ai_caller():
    """
    Initialize AI utilities by loading environment variables and setting up the Azure OpenAI client.
    """

    # Read Azure credentials from environment variables
    os.environ['AZURE_CLIENT_ID'] = os.getenv('AZURE_CLIENT_ID')
    os.environ['AZURE_CLIENT_SECRET'] = os.getenv('AZURE_CLIENT_SECRET')
    os.environ['AZURE_TENANT_ID'] = os.getenv('AZURE_TENANT_ID')

    default_credential = DefaultAzureCredential()

    token_provider = get_bearer_token_provider(default_credential, "https://cognitiveservices.azure.com/.default")

    global ai_client
    ai_client = AzureOpenAI(azure_endpoint=os.getenv('AZURE_OPENAI_ENDPOINT'),
        azure_ad_token_provider=token_provider,
        api_version="2023-12-01-preview")

# Optional tokenizer import to estimate tokens; if unavailable, fallback heuristic will be used
try:
    import tiktoken  # Optional; if unavailable, we use a heuristic
except Exception:
    tiktoken = None

def estimate_tokens(messages, model: str = "gpt-4o"):
    """
    Estimate token count for a list of messages.
    Tries tiktoken if available; falls back to a simple heuristic (~4 chars per token).
    """
    total = 0
    if tiktoken:
        try:
            enc = tiktoken.get_encoding("o200k_base")
        except Exception:
            enc = tiktoken.get_encoding("cl100k_base")
        for m in messages:
            content = str(m.get("content", ""))
            role = str(m.get("role", ""))
            total += len(enc.encode(content)) + len(enc.encode(role)) + 4
        return total
    # Fallback heuristic
    for m in messages:
        content = str(m.get("content", ""))
        role = str(m.get("role", ""))
        total += max(1, len(content) // 4) + max(1, len(role) // 4) + 4
    return total

def trim_messages(messages, max_turns: int | None = None, max_tokens: int | None = None, model: str = "gpt-4o"):
    """
    Trim messages to fit within max_turns or max_tokens while preserving all system messages.
    If max_tokens is provided, it takes precedence over max_turns.
    """
    if not messages:
        return messages

    system_msgs = [m for m in messages if m.get("role") == "system"]
    non_system = [m for m in messages if m.get("role") != "system"]

    # Deduplicate consecutive duplicates to reduce bloat
    deduped = []
    prev = None
    for m in non_system:
        if prev and prev.get("role") == m.get("role") and prev.get("content") == m.get("content"):
            continue
        deduped.append(m)
        prev = m
    non_system = deduped

    if max_tokens is not None:
        base = list(system_msgs)
        budget = max_tokens
        kept_rev = []
        for m in reversed(non_system):
            candidate = system_msgs + list(reversed(kept_rev)) + [m]
            if estimate_tokens(candidate, model) <= budget:
                kept_rev.append(m)
            else:
                break
        return system_msgs + list(reversed(kept_rev))

    if max_turns is not None and max_turns >= 0:
        return system_msgs + non_system[-max_turns:]

    return system_msgs + non_system
def generate_response(messages: list, model: str = "gpt-4o", stream: bool = True):
    response = ai_client.chat.completions.create(model=model,
        messages=messages,
        stream=stream)

    if stream:
        for chunk in response:
            if not chunk.choices or not chunk.choices[0].delta:
                continue
            if not chunk.choices[0].delta.content:
                continue
            # If the delta content is empty, skip to the next chunk
            if chunk.choices[0].finish_reason:
                yield "data: [DONE]\n\n"
                break
            delta = chunk.choices[0].delta.content
            if delta:
                yield f"data: {json.dumps({'choices': [{'delta': {'content': delta}}]})}\n\n"
        yield "data: [DONE]\n\n"
    else:
        return response.choices[0].message.content

def process_message(message: list, chat_id: str = None, model: str="gpt-4o", stream: bool=True): 
    """
    Process user message and generate AI response.
    Yields:
      - ai response chunks: str
    Returns:
      - conversation history: list (after stream is complete)
    """
    global chat_histories

    # Read LLM_NAME from .env if not provided
    if model is None or model == "gpt-4o":
        from dotenv import load_dotenv
        load_dotenv()
        env_model = os.getenv("LLM_NAME")
        if env_model:
            model = env_model

    if not chat_id:
        chat_id = generate_chat_id()

    if chat_id not in chat_histories:
        chat_histories[chat_id] = []

    new_history = chat_histories[chat_id].copy()
    new_history += message

    # Validate and ensure the messages list is properly formatted
    for msg in new_history:
        if "role" not in msg or "content" not in msg:
            raise ValueError("Each message must include 'role' and 'content' fields.")

    # Configure trimming parameters from environment (with safe defaults)
    max_turns_env = os.getenv("LLM_MAX_TURNS")
    max_tokens_env = os.getenv("LLM_MAX_TOKENS")
    reserve_env = os.getenv("LLM_RESERVE_TOKENS")

    try:
        max_turns = int(max_turns_env) if max_turns_env else 20
    except Exception:
        max_turns = 20

    try:
        reserve = int(reserve_env) if reserve_env else 5000
    except Exception:
        reserve = 5000

    try:
        max_tokens_budget = int(max_tokens_env) if max_tokens_env else 240000
    except Exception:
        max_tokens_budget = 240000

    budget = max_tokens_budget - reserve if max_tokens_budget > reserve else max_tokens_budget

    # Estimate tokens before trim
    tokens_before = estimate_tokens(new_history, model)
    # Apply trimming (prefers token budget; falls back to last N turns)
    trimmed_history = trim_messages(new_history, max_turns=max_turns, max_tokens=budget, model=model)
    tokens_after = estimate_tokens(trimmed_history, model)

    # Log diagnostics
    logger.info(f"[chat_id={chat_id}] model={model} messages_before={len(new_history)} tokens_before={tokens_before} messages_after={len(trimmed_history)} tokens_after={tokens_after} max_turns={max_turns} budget_tokens={budget}")

    full_ai_response_content = ""
    for chunk in generate_response(trimmed_history, model, stream=stream):
        yield chunk
        # Extract content from the chunk to build full_ai_response_content for history
        if chunk.startswith("data:"):
            line = chunk.replace("data: ", "").strip()
            if line != "[DONE]":
                try:
                    data = json.loads(line)
                    delta = data.get('choices', [{}])[0].get('delta', {}).get('content')
                    if delta:
                        full_ai_response_content += delta
                except json.JSONDecodeError:
                    pass # Ignore parse errors

    # Append AI response to history
    trimmed_history.append({"role": "assistant", "content": full_ai_response_content})
    chat_histories[chat_id] = trimmed_history

    return chat_id # Return chat_id after the stream is complete
