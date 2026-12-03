"""The ``aws`` provider: AWS Secrets Manager (design §8.8).

One ``GetSecretValue`` call (``POST`` to ``secretsmanager.<region>.amazonaws.com`` with
``X-Amz-Target: secretsmanager.GetSecretValue``), signed with SigV4 by botocore from the AWS default
credential chain (EKS Pod Identity, IRSA, instance role — decision Q33) and sent by our HTTP client. The
secret's ``SecretString`` is a JSON object with one key per secret name.
"""

import asyncio
import json
from collections.abc import Callable, Collection, Mapping
from typing import Any

import httpx

from ai_review.adapters.llm.credentials import default_aws_credentials, sign_aws_request
from ai_review.adapters.secrets import pick
from ai_review.domain.secrets import SecretValue
from ai_review.ports.secrets import SecretProblem, SecretsUnavailable

TIMEOUT_S = 10.0
_TRANSIENT = {"ThrottlingException", "InternalServiceError", "InternalFailure", "ServiceUnavailable"}
_ADVICE = {
    "ResourceNotFoundException": "does not exist (check secret_id and region)",
    "AccessDeniedException": "access denied: the pod's role needs secretsmanager:GetSecretValue on it",
    "DecryptionFailure": "cannot be decrypted: the role needs kms:Decrypt on its key",
    "UnrecognizedClientException": "the AWS credentials were refused",
    "InvalidSignatureException": "the AWS credentials were refused",
    "ExpiredTokenException": "the AWS credentials have expired",
}


class AwsSecretProvider:
    kind = "aws"

    def __init__(
        self,
        *,
        url: str,
        region: str,
        secret_id: str,
        client: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
        load_credentials: Callable[[], Any] = default_aws_credentials,
    ) -> None:
        self._client = client
        self._url = url.rstrip("/") + "/"
        self._region = region
        self._secret_id = secret_id
        self._load_credentials = load_credentials

    def _fail(self, problem: str, *, transient: bool = False) -> SecretsUnavailable:
        return SecretsUnavailable(self.kind, [SecretProblem("provider", problem, transient)])

    async def load(self, required: Collection[str], optional: Collection[str]) -> Mapping[str, SecretValue]:
        try:
            credentials = await asyncio.to_thread(self._load_credentials)
        except Exception:
            raise self._fail("no AWS credentials (the pod's role: EKS Pod Identity or IRSA)") from None
        request = httpx.Request(
            "POST",
            self._url,
            content=json.dumps({"SecretId": self._secret_id}).encode(),
            headers={
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": "secretsmanager.GetSecretValue",
            },
        )
        request.headers.update(
            sign_aws_request(request, credentials, region=self._region, service="secretsmanager")
        )
        request.extensions["timeout"] = httpx.Timeout(TIMEOUT_S).as_dict()
        try:
            async with self._client() as http:  # one call at start: a client of its own
                response = await http.send(request)
        except httpx.HTTPError:
            raise self._fail(f"{self._url} is unreachable", transient=True) from None
        secret = f"secret {self._secret_id!r}"
        if response.status_code != 200:
            code = _error_code(response)
            if code in _ADVICE:
                raise self._fail(f"{secret} {_ADVICE[code]}")
            transient = code in _TRANSIENT or response.status_code >= 500
            raise self._fail(f"{secret}: AWS answered {response.status_code} {code}", transient=transient)
        try:
            text = response.json()["SecretString"]
        except KeyError, TypeError, ValueError:
            raise self._fail(f"{secret} has no SecretString (binary secrets are not supported)") from None
        try:
            fields = json.loads(text)
        except TypeError, ValueError:
            raise self._fail(f"{secret} is not a JSON object of secret names") from None
        if not isinstance(fields, dict):
            raise self._fail(f"{secret} is not a JSON object of secret names")
        return pick(self.kind, fields, required, optional)


def _error_code(response: httpx.Response) -> str:
    """AWS JSON errors name their type in ``__type`` (``…#ResourceNotFoundException``) or a header."""
    try:
        raw = str(response.json().get("__type") or "")
    except ValueError, AttributeError:
        raw = ""
    raw = raw or response.headers.get("x-amzn-errortype", "")
    return raw.split("#")[-1].split(":")[0] or "unknown error"
