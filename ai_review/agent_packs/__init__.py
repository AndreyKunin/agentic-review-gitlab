r"""Agent packs (design §4.14): the files a coding agent needs to run an AI review of a merge request with the
Tier 3 service — the one instruction text (``instructions.md``) in each agent's wrapper, its MCP
configuration, an optional tool approval and a README.

The differences between agents are data (``manifest.yaml`` and the ``<agent>/`` templates); this one renderer
serves every pack. Templates hold ``{{name}}`` placeholders, filled from the installation's values and the
agent's entry in the manifest; a placeholder left over is an error. ``\{{name}}`` stays ``{{name}}``: an
agent's own placeholder, such as Gemini CLI's ``{{args}}``. Rendering is deterministic, with LF line
endings.

A file marked ``printed`` is not written into the project: it is the entry for the developer's own settings
(Cline and Goose cannot read the MCP server from the project, design §4.14), and the command prints it with
where it goes.

An option (``--approval``, ``--private-network``) either adds a file of the pack or, where the agent keeps the
setting in a shared file, changes values (``options`` in the manifest).

``write`` never overwrites a file it did not write: it keeps the SHA-256 of each file it wrote in
``RECORD_PATH`` of the project, and replaces a file only while it still has the recorded content. Two packs
that need different content at the same path (Claude Code and GitHub Copilot both read ``.mcp.json``) are
refused: the record also names the agent each file was written for.
"""

import base64
import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml

RECORD_PATH = ".ai-review/agent-packs.json"
SCOPE = "read_user"
SERVER_NAME = "ai-review"
_PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")


class PackError(Exception):
    """A pack that cannot be rendered or written; the message says why and what to do."""


@dataclass(frozen=True)
class Installation:
    """The installation's values a pack carries: none of them is a secret."""

    service_url: str  # the service's address, e.g. https://ai-review.example.com
    client_id: str  # of the installation's GitLab OAuth application
    callback_ports: tuple[int, ...]  # the main port first, then the spares

    @property
    def mcp_url(self) -> str:
        return self.service_url.rstrip("/") + "/mcp"


@dataclass(frozen=True)
class PackFile:
    template: str  # under ai_review/agent_packs/
    path: str  # in the project, POSIX
    optional: str | None = None  # the option that adds it, e.g. "approval"
    printed: bool = False  # for the developer's own settings at ``path``: printed, never written


@dataclass(frozen=True)
class Agent:
    id: str
    title: str
    status: str  # supported | not supported
    note: str
    files: tuple[PackFile, ...]
    values: Mapping[str, str]  # the agent's own placeholders
    redirect_uris: tuple[str, ...]  # "{port}" stands for each callback port, "{codex_id}" for Codex's id
    options: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # option → the values it changes

    @property
    def offered_options(self) -> frozenset[str]:
        return frozenset(self.options) | {f.optional for f in self.files if f.optional}

    @property
    def has_pack(self) -> bool:
        return bool(self.files)


@dataclass(frozen=True)
class Manifest:
    skill_version: int
    agents: tuple[Agent, ...]

    def agent(self, agent_id: str) -> Agent:
        for agent in self.agents:
            if agent.id == agent_id:
                return agent
        known = ", ".join(a.id for a in self.agents)
        raise PackError(f"there is no agent {agent_id!r}; the agents are: {known}")


def _read(name: str) -> str:
    return resources.files(__name__).joinpath(name).read_bytes().decode()


def load_manifest() -> Manifest:
    data: dict[str, Any] = yaml.safe_load(_read("manifest.yaml"))
    agents = tuple(
        Agent(
            id=entry["id"],
            title=entry["title"],
            status=entry["status"],
            note=entry.get("note", ""),
            files=tuple(PackFile(**f) for f in entry.get("files", ())),
            values={k: str(v) for k, v in entry.get("values", {}).items()},
            redirect_uris=tuple(entry.get("redirect_uris", ())),
            options={
                name: {k: str(v) for k, v in changes.items()}
                for name, changes in (entry.get("options") or {}).items()
            },
        )
        for entry in data["agents"]
    )
    return Manifest(skill_version=int(data["skill_version"]), agents=agents)


def check_service_url(url: str, *, allow_plain_http: bool = False) -> str:
    """The service's address, as developers reach it: HTTPS (plain HTTP only where tests allow it), a host,
    no query, and not the ``/mcp`` endpoint itself."""
    parts = urlsplit(url.strip())
    schemes = ("https", "http") if allow_plain_http else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        raise PackError(
            "--service-url must be the service's https:// address, e.g. https://ai-review.example.com; "
            f"got {url!r}"
        )
    if parts.query or parts.fragment or any(c in url for c in "\"'\\ <>{}"):
        raise PackError(f"--service-url must be a plain address, without a query or quotes; got {url!r}")
    if parts.path.rstrip("/").endswith("/mcp"):
        raise PackError("--service-url is the service's address; the pack adds /mcp itself")
    return url.strip().rstrip("/")


def render(
    manifest: Manifest, agent: Agent, installation: Installation, options: Iterable[str] = ()
) -> dict[str, bytes]:
    """The pack's files, by their path: the agent's files (an optional one only with its option) and printed
    ones. An option the agent does not offer is refused."""
    if not agent.has_pack:
        raise PackError(_no_pack(agent))
    chosen = set(options)
    unknown = sorted(chosen - agent.offered_options)
    if unknown:
        offered = ", ".join(f"--{o}" for o in sorted(agent.offered_options)) or "none"
        raise PackError(f"{agent.title} has no --{unknown[0]} (its options: {offered})")
    ports = installation.callback_ports
    values: dict[str, str] = {
        "service_url": installation.mcp_url,
        "client_id": installation.client_id,
        "scope": SCOPE,
        "server": SERVER_NAME,
        "skill_version": str(manifest.skill_version),
        "callback_port": str(ports[0]),
        "spare_ports": ", ".join(str(p) for p in ports[1:]) or "none",
    }
    own = dict(agent.values)
    for option in sorted(chosen):
        own |= agent.options.get(option, {})
    values |= {k: _fill(v, values, f"manifest: {agent.id}.{k}") for k, v in own.items()}
    values["instructions"] = _fill(_read("instructions.md"), values, "instructions.md").rstrip("\n")
    files: dict[str, bytes] = {}
    for pack_file in agent.files:
        if pack_file.optional and pack_file.optional not in chosen:
            continue
        text = _fill(_read(pack_file.template), values, pack_file.template)
        _check_format(pack_file.path, text)
        files[pack_file.path] = text.replace("\r\n", "\n").encode()
    return files


def codex_callback_id(mcp_url: str) -> str:
    """The id Codex appends to its callback path when GitLab does not advertise issuer support: base64url of
    the first 9 bytes of SHA-256 over the server's URL, normalised as Codex's ``url`` crate does it (scheme
    and host in lower case, no default port). ``codex-rs/rmcp-client/src/oauth_callback.rs``; its test vector:
    ``https://example.com/mcp`` → ``w9gKTtkB7gWy``."""
    parts = urlsplit(mcp_url)
    default = {"https": 443, "http": 80}.get(parts.scheme.lower())
    host = (parts.hostname or "").lower()
    netloc = host if parts.port in (None, default) else f"{host}:{parts.port}"
    normal = f"{parts.scheme.lower()}://{netloc}{parts.path or '/'}" + (
        f"?{parts.query}" if parts.query else ""
    )
    return base64.urlsafe_b64encode(hashlib.sha256(normal.encode()).digest()[:9]).decode().rstrip("=")


def redirect_uris(
    manifest: Manifest, agent_ids: Sequence[str], ports: Sequence[int], service_url: str | None = None
) -> list[str]:
    """The callback addresses the GitLab OAuth application must list for these agents (all agents with a
    pack when none is named), in the manifest's order, without repeats (design §4.14). Codex's address needs
    the service's URL."""
    agents = (
        [manifest.agent(a) for a in agent_ids] if agent_ids else [a for a in manifest.agents if a.has_pack]
    )
    for agent in agents:
        if agent.status != "supported":
            raise PackError(_no_pack(agent))
    found: list[str] = []
    for agent in agents:
        for uri in agent.redirect_uris:
            if "{codex_id}" in uri:
                if service_url is None:
                    raise PackError(
                        f"{agent.title}'s callback address depends on the service: give --service-url"
                    )
                uri = uri.replace("{codex_id}", codex_callback_id(service_url.rstrip("/") + "/mcp"))
            for one in [uri.replace("{port}", str(p)) for p in ports] if "{port}" in uri else [uri]:
                if one not in found:
                    found.append(one)
    return found


@dataclass(frozen=True)
class Written:
    path: str
    action: str  # "written", "updated" or "unchanged"


def write(project: Path, files: Mapping[str, bytes], agent_id: str) -> list[Written]:
    """Writes ``files`` of ``agent_id``'s pack into ``project``. A file that exists is replaced only if this
    command wrote it, it still has that content, and it was written for the same agent (or has the same
    content); otherwise nothing at all is written. The record keeps every file's SHA-256 and agent."""
    record_file = project / RECORD_PATH
    record, owners = _load_record(record_file)
    refused = []
    for path, content in files.items():
        target = project / PurePosixPath(path)
        if not target.exists():
            continue
        if record.get(path) != _sha(target.read_bytes()):
            why = (
                "it was not written by ai-review agent-pack" if path not in record else "it was changed since"
            )
            refused.append(f"{path}: exists and {why}")
        elif owners.get(path, agent_id) != agent_id and target.read_bytes() != content:
            refused.append(f"{path}: the {owners[path]} pack needs other content in the same file")
    if refused:
        raise PackError(
            "nothing written, because these files would be overwritten:\n  "
            + "\n  ".join(refused)
            + "\nMerge the pack's content into them by hand, or move them away and run the command again."
        )
    done = []
    for path, content in files.items():
        target = project / PurePosixPath(path)
        if target.exists():
            action = "unchanged" if target.read_bytes() == content else "updated"
        else:
            action = "written"
        if action != "unchanged":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        record[path] = _sha(content)
        owners[path] = agent_id
        done.append(Written(path, action))
    record_file.parent.mkdir(parents=True, exist_ok=True)
    record_file.write_bytes(_record_bytes(record, owners))
    return done


def list_lines(manifest: Manifest) -> Iterable[str]:
    for agent in manifest.agents:
        files = ", ".join(
            f.path + (f" (with --{f.optional})" if f.optional else "") + (" (printed)" if f.printed else "")
            for f in agent.files
        )
        pack = f"writes {files}" if files else "no pack yet" if agent.status == "supported" else agent.note
        yield f"{agent.id}\t{agent.title}\t{agent.status}\t{pack}"


def _no_pack(agent: Agent) -> str:
    if agent.status != "supported":
        return f"{agent.title} is not supported: {agent.note}"
    return f"{agent.title} is supported, but its pack is not available yet"


def _fill(text: str, values: Mapping[str, str], source: str) -> str:
    kept = "\x00"  # an escaped "\{{" is the agent's own placeholder; NUL never occurs in a template
    text = text.replace("\\{{", kept)
    missing = sorted({m for m in _PLACEHOLDER.findall(text) if m not in values})
    if missing:
        raise PackError(f"{source}: no value for {', '.join(missing)}")
    return _PLACEHOLDER.sub(lambda m: values[m.group(1)], text).replace(kept, "{{")


def _check_format(path: str, text: str) -> None:
    """Every file parses in its agent's format before anything is written."""
    try:
        if path.endswith(".json"):
            json.loads(text)
        elif path.endswith(".toml"):
            tomllib.loads(text)
        elif path.endswith((".yaml", ".yml")):
            yaml.safe_load(text)
        elif path.endswith(".md") and text.startswith("---\n"):
            yaml.safe_load(text.split("---\n", 2)[1])
    except (ValueError, yaml.YAMLError, tomllib.TOMLDecodeError) as error:
        raise PackError(f"{path}: the rendered file does not parse: {error}") from None


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _load_record(record_file: Path) -> tuple[dict[str, str], dict[str, str]]:
    """The SHA-256 and the agent of each file written; a record from before agents were kept has none."""
    if not record_file.exists():
        return {}, {}
    try:
        data = json.loads(record_file.read_bytes())
        files = {str(k): str(v) for k, v in data["files"].items()}
        agents = {str(k): str(v) for k, v in (data.get("agents") or {}).items()}
        return files, agents
    except ValueError, KeyError, AttributeError:
        raise PackError(f"{RECORD_PATH} cannot be read; move it away and run the command again") from None


def _record_bytes(record: Mapping[str, str], owners: Mapping[str, str]) -> bytes:
    data = {
        "comment": "Files ai-review agent-pack wrote, with their SHA-256 and the agent they were written "
        "for: it replaces only these, unchanged.",
        "files": dict(sorted(record.items())),
        "agents": dict(sorted(owners.items())),
    }
    return (json.dumps(data, indent=2) + "\n").encode()
