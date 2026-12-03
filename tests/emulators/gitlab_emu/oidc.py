"""CI ID tokens for gitlab-emu: RS256-signed JWTs and their JWKS, as GitLab publishes them.

GitLab's discovery document lives at ``/.well-known/openid-configuration`` and names
``/oauth/discovery/keys`` as the JWKS (checked against gitlab.com's). Claims follow GitLab's ID-token
reference;
in a merge-request pipeline ``project_id`` is the source project — a fork's id for a fork MR. Tests can mint
wrong tokens too: another project, another audience, expired, signed by another key, unsigned.
"""

import time
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

KEY_ID = "gitlab-emu-1"


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass
class TokenIssuer:
    issuer: str
    key: rsa.RSAPrivateKey = field(default_factory=_new_key)
    stranger: rsa.RSAPrivateKey = field(default_factory=_new_key)  # signs "forged" tokens

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "jwks_uri": f"{self.issuer}/oauth/discovery/keys",
            "id_token_signing_alg_values_supported": ["RS256"],
            "response_types_supported": ["id_token"],
            "subject_types_supported": ["public", "pairwise"],
        }

    def jwks(self) -> dict[str, Any]:
        jwk = RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": KEY_ID, "use": "sig", "alg": "RS256"}]}

    def mint(
        self,
        *,
        project_id: int,
        project_path: str,
        audience: str,
        sha: str,
        pipeline_id: int = 1000,
        job_id: int = 5000,
        ref: str = "main",
        now: float | None = None,
        lifetime_s: int = 300,
        signing: str = "valid",  # valid | stranger | none
        extra: dict[str, Any] | None = None,
    ) -> str:
        issued = int(now if now is not None else time.time())
        namespace = project_path.rsplit("/", 1)[0]
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": f"project_path:{project_path}:ref_type:branch:ref:{ref}",
            "aud": audience,
            "iat": issued,
            "nbf": issued - 5,
            "exp": issued + lifetime_s,
            "jti": f"emu-{job_id}",
            "namespace_path": namespace,
            "project_id": str(project_id),
            "project_path": project_path,
            "pipeline_id": str(pipeline_id),
            "pipeline_source": "merge_request_event",
            "job_id": str(job_id),
            "ref": ref,
            "ref_type": "branch",
            "ref_protected": "false",
            "sha": sha,
            **(extra or {}),
        }
        if signing == "none":
            return jwt.encode(claims, key="", algorithm="none")
        key = self.key if signing == "valid" else self.stranger
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KEY_ID})
