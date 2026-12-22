"""Vertex Decisions API for trusted automation roles with local user ADC."""

import asyncio
import time
from pathlib import Path

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from ..config import VERTEX_PROJECT, _read_env
from ..models import CallRecord, Usage, cost_cny, list_cost

MODEL = "gemini-decision-2"


def parse_result(data):
    try:
        answer = data["answers"]["push"]
        probability = answer["noul"]
        usage = data["usage"]
        tokens = usage["total_input_tokens"]
        if (
            answer.get("type", "noul") == "noul"
            and type(probability) in (int, float)
            and 0 <= probability <= 1
            and type(tokens) is int
            and tokens > 0
            and usage.get("total_output_tokens", 0) == 0
        ):
            return float(probability), Usage(input=tokens, requests=1)
    except (AttributeError, KeyError, TypeError):
        pass
    raise ValueError("invalid decision response")


class VertexDecisions:
    """Only the host resolves credentials. Each pool serializes its calls."""

    def __init__(self, files):
        self.files = files
        self.credentials = {}

    def _token(self, alias, project):
        path = Path(self.files[alias])
        if not path.is_absolute():
            raise ValueError("expected absolute ADC file path")
        stamp = path.stat().st_mtime_ns
        key = (alias, project)
        previous, creds = self.credentials.get(key, (None, None))
        if previous != stamp:
            creds = Credentials.from_authorized_user_file(str(path))
            if creds.quota_project_id != project:
                raise ValueError("unexpected ADC quota project")
            self.credentials[key] = stamp, creds
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    async def decide(self, cfg, spec, prompt, content, budget, authorize):
        if (
            spec.name not in self.files
            or not spec.vertex
            or spec.model != MODEL
            or spec.location != "global"
            or spec.api_version not in ("v1", "v1beta1")
            or spec.price_input <= 0
        ):
            raise PermissionError("unconfigured decision model")
        project = _read_env(cfg.credentials).get(spec.project_env or "GOOGLE_CLOUD_PROJECT", "")
        if not VERTEX_PROJECT.fullmatch(project):
            raise ValueError("missing Vertex project")
        url = (
            f"https://aiplatform.googleapis.com/{spec.api_version}/projects/"
            f"{project}/locations/global/decisions"
        )
        payload = {
            "model": MODEL,
            "input": content,
            "questions": {"push": {"type": "noul", "instructions": prompt}},
        }
        estimate = cost_cny(spec, Usage(input=len(prompt.encode()) + len(content.encode()) + 512))
        record = CallRecord(
            "automation",
            spec.name,
            "noul",
            model_id=MODEL,
            service="judge",
            channel=spec.channel,
            status="error",
            list_currency=spec.price_currency,
            cost_cny=estimate,
            list_cost=estimate / spec.cny_per_unit,
        )
        try:
            async with asyncio.timeout(min(12, spec.timeout_seconds)):
                token = await asyncio.to_thread(self._token, spec.name, project)
                headers = {"Authorization": f"Bearer {token}", "X-Goog-User-Project": project}
                async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                    await authorize()
                    budget.reserve(estimate)
                    start = time.monotonic()
                    try:
                        response = await client.post(url, headers=headers, json=payload)
                        response.raise_for_status()
                        probability, usage = parse_result(response.json())
                        record.usage = usage
                        record.cost_cny = cost_cny(spec, usage)
                        record.list_cost = list_cost(spec, usage)
                        record.status = "ok"
                        record.responses = 1
                    finally:
                        record.latency_s = time.monotonic() - start
                        budget.settle(estimate, record)
                return probability
        except PermissionError:
            raise
        except (GoogleAuthError, httpx.HTTPError, TimeoutError, ValueError, OSError, KeyError):
            raise ConnectionError("decision provider unavailable") from None
