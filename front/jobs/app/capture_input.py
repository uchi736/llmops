"""Consume a reviewed, region-local export of the actual pre-generation request."""

import json
import re
import unicodedata
from eval_contract import require, digest, identifier, number, fields, count


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def capture(raw):
    # Explicit allowlist. Never copy trace.output, old scores, auth headers, or tool definitions.
    require(raw.get("approved") is True and raw.get("allow_inference") is True)
    require(raw["origin"] in ("production", "public"))
    request = raw["request"]
    messages = request["messages"]
    require(isinstance(messages, list) and messages and messages[-1]["role"] in ("user", "tool"))
    clean = []
    pending = set()
    for msg in messages:
        role = msg["role"]
        require(role in ("system", "user", "assistant", "tool"))
        require((role == "tool") == bool(pending), "incomplete tool exchange")
        if role == "assistant" and "tool_calls" in msg:
            fields(msg, ("role", "content", "tool_calls"))
            require(msg["content"] is None or isinstance(msg["content"], str))
            require(isinstance(msg["tool_calls"], list) and msg["tool_calls"])
            for call in msg["tool_calls"]:
                fields(call, ("id", "type", "function"))
                fields(call["function"], ("name", "arguments"))
                require(call["type"] == "function" and identifier(call["id"]) not in pending)
                identifier(call["function"]["name"])
                require(isinstance(call["function"]["arguments"], str))
                pending.add(call["id"])
        else:
            require(isinstance(msg["content"], str) and msg["content"].strip())
            if role == "tool":
                fields(msg, ("role", "content", "tool_call_id"))
                require(msg["tool_call_id"] in pending)
                pending.remove(msg["tool_call_id"])
            else:
                fields(msg, ("role", "content"))
        clean.append(msg)
    require(not pending, "unfinished tool exchange")
    require(any(m["role"] == "user" for m in clean))
    docs = raw["documents"]
    require(isinstance(docs, list) and raw["retrieval"] in ("none", "empty", "presented"))
    require((raw["retrieval"] == "presented") == bool(docs))
    source = "\n".join(m["content"] for m in clean if m["role"] == "system")
    pos = 0
    documents = []
    for d in docs:
        require(isinstance(d["text"], str) and d["text"].strip())
        start = source.find(d["text"], pos)
        require(start >= pos, "unverified document or order")
        pos = start + len(d["text"])
        documents.append({"text": d["text"], "version": identifier(d["version"])})
    params = request["generation"]
    require(set(params) <= {"temperature", "top_p", "max_tokens", "seed", "stop"})
    number(params["temperature"], 0, 2)
    require(type(params["max_tokens"]) is int and params["max_tokens"] > 0)
    if "seed" in params:
        count(params["seed"])
    if "top_p" in params:
        number(params["top_p"])
    if "stop" in params:
        stop = params["stop"]
        require(
            isinstance(stop, str) or isinstance(stop, list) and all(isinstance(v, str) for v in stop)
        )
    out = {k: identifier(raw[k]) for k in ("app", "node", "app_version", "node_version")}
    out.update(
        retrieval=raw["retrieval"],
        messages=clean,
        documents=documents,
        generation=params,
        group=digest(raw["group"]),
        stratum=identifier(raw.get("stratum", raw["app"])),
        weight=number(raw.get("weight", 1), 1e-9, 1e9),
    )
    for field in ("gold", "schema"):
        if field in raw:
            if field == "schema":
                require(isinstance(raw[field], dict) and "$ref" not in json.dumps(raw[field]))
            out[field] = raw[field]
    # Defense in depth. The local reviewer must de-identify free text before approval.
    require(
        not re.search(
            r"(?i)bearer\s+\S+|sk-[\w-]{10,}|[\w.+-]+@[\w.-]+\.\w+", json.dumps(out, ensure_ascii=False)
        ),
        "redaction required",
    )
    return out


def review_rows(trace):
    """Convert a local Langfuse trace export to drafts. Never trust approval in a trace."""
    metadata = trace.get("metadata") or {}
    excluded = {
        "experiment",
        "evaluation",
        "development",
        "monitoring",
        "caller:bench",
        "caller:probe",
        "offline-eval",
        "scorer",
    }
    labels = set(trace.get("tags") or []) | {
        trace.get("environment"),
        trace.get("userId"),
        metadata.get("caller"),
        metadata.get("origin"),
    }
    if labels & excluded or metadata.get("dify_message_id"):
        return
    for node in [trace, *(trace.get("observations") or [])]:
        source = (node.get("metadata") or {}).get("evaluation_input")
        if not isinstance(source, dict) or source.get("origin") != "production":
            continue
        item = {
            k: source[k]
            for k in (
                "app",
                "node",
                "app_version",
                "node_version",
                "category",
                "stratum",
                "origin",
                "retrieval",
            )
            if k in source
        }
        item["group"] = digest(source["group"])
        item["conversation"] = digest(source["conversation"])
        item["documents"] = [
            {k: doc.get(k) for k in ("text", "version")} for doc in source.get("documents", [])
        ]
        request = source.get("request") or {}
        item["request"] = {k: request.get(k) for k in ("messages", "generation")}
        yield dict(item, purpose="compare", approved=False, allow_inference=False)


if __name__ == "__main__":
    import argparse
    import os
    from eval_contract import encode

    parser = argparse.ArgumentParser(description="Draft a local review queue from Langfuse JSONL")
    parser.add_argument("traces")
    parser.add_argument("drafts")
    args = parser.parse_args()
    os.umask(0o077)
    with (
        open(args.traces, encoding="utf8") as records,
        open(args.drafts, "x", encoding="utf8") as drafts,
    ):
        for line in records:
            if line.strip():
                for draft in review_rows(json.loads(line)):
                    print(encode(draft), file=drafts)
