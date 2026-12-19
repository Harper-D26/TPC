import http.client
import json
import time
from urllib.parse import urlsplit

from .io_utils import encode, read, write


def public_translation(q):
    # The frozen reviewed tree parses the English body independently. These two
    # clauses express party size and duration for the legacy proposal generator.
    return dict(q, hard_logic=[], hard_logic_py=[
        f"result=(people_count(plan)=={int(q['people_number'])})",
        f"result=(day_count(plan)=={int(q['days'])})",
    ])


def from_service(q, config, work, deadline, validate):
    url = urlsplit(config["base_url"])
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1") or url.username or url.password:
        raise ValueError("The registered model service must use a local loopback address")
    ledger = work / "requests.json"
    attempts = read(ledger) if ledger.is_file() else []
    reason = "request_cap"
    response = None
    for _ in range(2):
        remaining = deadline - time.monotonic()
        if len(attempts) >= 10 or remaining <= 0.05:
            break
        request = dict(model=config["model"], temperature=0, messages=[
            {"role": "system", "content": "Translate the visible English travel requirements to JSON {\"clauses\":[...]} using restricted ChinaTravel DSL statements that set result. Available examples: result=(people_count(plan)==2), result=(day_count(plan)==3). Preserve scope and alternatives. Return an empty list for unsupported constraints."},
            {"role": "user", "content": encode(q).decode("utf-8")},
        ])
        attempts.append({"ordinal": len(attempts) + 1, "status": "dispatched"})
        write(ledger, attempts)
        connection = http.client.HTTPConnection(url.hostname, url.port or 80,
                                                timeout=min(config["request_timeout"], remaining))
        try:
            connection.request("POST", url.path.rstrip("/") + "/chat/completions", encode(request),
                               {"Content-Type": "application/json"})
            reply = connection.getresponse()
            if reply.status != 200:
                raise ValueError(f"HTTP {reply.status}")
            raw = reply.read(131073)
            if len(raw) > 131072:
                raise ValueError("Oversized completion")
            body = json.loads(raw)
            clauses = json.loads(body["choices"][0]["message"]["content"])["clauses"]
            if not isinstance(clauses, list) or not 1 <= len(clauses) <= 64 or not all(
                    isinstance(x, str) and 0 < len(x) <= 8192 for x in clauses):
                raise ValueError("Invalid clause list")
            candidate = dict(q, hard_logic=[], hard_logic_py=clauses)
            if not validate(candidate):
                raise ValueError("Invalid DSL")
            response = candidate
            attempts[-1].update(status="accepted", usage=body.get("usage", {}))
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, IndexError) as exc:
            reason = type(exc).__name__ + ": " + str(exc)
            attempts[-1].update(status="failed", reason=reason)
        finally:
            connection.close()
            write(ledger, attempts)
        if response is not None:
            return response, "model", attempts
    return public_translation(q), "local_after_" + reason, attempts
