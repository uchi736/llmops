"""HQ checks explicit routes against the deployment inventory and live /models."""

import argparse
import json
import os
import re
import urllib.request

from eval_contract import ROLES, digest, encode, fields, read, require, validate_routes


def served(url):
    headers = {"Authorization": "Bearer " + os.getenv("SERVE_API_KEY", "EMPTY")}
    request = urllib.request.Request(url.rstrip("/") + "/models", headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        return {m["id"] for m in json.load(response)["data"]}


def inspect_routes(inventory, env, probe=served, *, after_switch=False, recovery=False):
    require(env.get("LITELLM_CONFIG", "litellm.yaml") == "litellm.yaml", "central tracing")
    if recovery and "llm-std-stg" not in inventory:
        fields(inventory, ("llm-std", "sys-judge"))
    else:
        fields(inventory, ROLES)
    identities, weights, deployments = {}, [], []
    for role, prefix in zip(ROLES, ("CHAT", "STG", "JUDGE")):
        if recovery and role == "llm-std-stg":
            continue
        settings = dict(inventory[role])
        fields(settings, ("url", "model", "revision", "quantization", "image", "template", "options"))
        require(all(isinstance(v, str) and v.strip() for v in settings.values()))
        url = settings.pop("url")
        require(
            url == env.get(f"SERVE_{prefix}_URL")
            and settings["model"] == env.get(f"SERVE_{prefix}_MODEL"),
            "missing or inconsistent route",
        )
        require(re.fullmatch("[a-f0-9]{40,64}", settings["revision"]), "unpinned weights")
        require(re.search(r"sha256:[a-f0-9]{64}$", settings["image"]), "unpinned image")
        require(settings["model"] in probe(url), "unexpected upstream")
        if role == "llm-std-stg" and not after_switch:
            require(
                (env.get("SERVE_CHAT_URL"), env.get("SERVE_CHAT_MODEL")) != (url, settings["model"]),
                "same upstream",
            )
        weights.append((settings["model"], settings["revision"]))
        deployments.append(digest(settings))
        identities[role] = digest([url, settings])
    if recovery:
        return identities
    identities["shared_judge"] = weights[2] in weights[:2]
    if not after_switch:
        require(deployments[0] != deployments[1], "identical deployments")
        validate_routes(identities)
    return identities


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory")
    parser.add_argument("--after-switch", action="store_true")
    args = parser.parse_args()
    print(encode(inspect_routes(read(args.inventory), os.environ, after_switch=args.after_switch)))
