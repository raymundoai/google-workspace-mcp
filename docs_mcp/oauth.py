"""
Servidor de autorização OAuth 2.1 (com PKCE) mínimo, pro Custom Connector do
Claude conseguir se conectar neste MCP remoto.

Copiado do MCP de certidões sem mudança de lógica — esta camada é agnóstica de
domínio. Se um bug aparecer aqui, corrigir nos dois.

Por quê: a conta usada pra testar não tem acesso à feature "Request headers"
do Claude (Bearer token direto) — ela está em beta fechado. Sem ela, o Claude
tenta automaticamente o fluxo OAuth completo (com Dynamic Client Registration)
ao conectar um custom connector. Este módulo implementa o lado do servidor
desse fluxo.

Desenho: SEM banco de dados. Todo "registro" (client OAuth, código de
autorização, access/refresh token) é um JWT assinado (HS256) e autocontido —
"verificar" é só validar a assinatura na hora de usar. Isso funciona bem com
o Cloud Run escalando a zero: nada precisa sobreviver entre instâncias além
da própria chave de assinatura (MCP_OAUTH_SIGNING_KEY, no Secret Manager).

Não existe conta de usuário/login do Google nessa camada: no lugar disso, uma
senha compartilhada POR PESSOA (account owner, operations user — configuradas em
MCP_OAUTH_USUARIOS, JSON tipo {"rafael": "senha...", "jaime": "senha..."}).
Quem loga em /consent vira o "subject" do token emitido — e é isso que server.py
usa pra escolher a credencial do Google Docs de cada um (ver google_docs.py).
"""

from __future__ import annotations

import hmac
import json
import os
import time
from typing import Any

import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

_ALG = "HS256"
_CLIENT_TTL = 5 * 365 * 24 * 3600  # client OAuth "não expira" na prática
_PENDING_TTL = 5 * 60  # 5 min pra completar o formulário de senha em /consent
_CODE_TTL = 2 * 60  # 2 min pra trocar o code pelo token em /token
_ACCESS_TTL = 12 * 3600  # 12h
_REFRESH_TTL = 180 * 24 * 3600  # 180 dias


def _signing_key() -> str:
    return os.environ["MCP_OAUTH_SIGNING_KEY"]


def _usuarios() -> dict[str, str]:
    return json.loads(os.environ.get("MCP_OAUTH_USUARIOS", "{}"))


def _encode(typ: str, payload: dict[str, Any], ttl: int) -> str:
    now = int(time.time())
    body = {**payload, "typ": typ, "iat": now, "exp": now + ttl}
    return jwt.encode(body, _signing_key(), algorithm=_ALG)


def _decode(typ: str, token: str) -> dict[str, Any] | None:
    try:
        body = jwt.decode(token, _signing_key(), algorithms=[_ALG])
    except jwt.PyJWTError:
        return None
    if body.get("typ") != typ:
        return None
    return body


def usuarios_disponiveis() -> list[str]:
    return sorted(_usuarios().keys())


def verificar_senha(usuario: str, senha: str) -> bool:
    esperado = _usuarios().get(usuario)
    return esperado is not None and hmac.compare_digest(senha.encode(), esperado.encode())


def usuario_atual() -> str:
    """Identidade (subject) do token de acesso da requisição MCP em curso.
    Fora de um request HTTP autenticado (ex.: teste local via stdio), cai no
    MCP_USUARIO_LOCAL — assim o dev local não precisa passar pelo OAuth."""
    token = get_access_token()
    if token and token.subject:
        return token.subject
    return os.environ.get("MCP_USUARIO_LOCAL", "local")


# ---------------------------------------------------------------------------
# Fluxo /authorize -> /consent (senha) -> redirect com o code
# ---------------------------------------------------------------------------

def decodificar_pending(pending: str) -> dict[str, Any] | None:
    return _decode("pending", pending)


def gerar_authorization_code(pending_data: dict[str, Any], usuario: str) -> str:
    return _encode(
        "code",
        {
            "client_id": pending_data["client_id"],
            "code_challenge": pending_data["code_challenge"],
            "redirect_uri": pending_data["redirect_uri"],
            "redirect_uri_provided_explicitly": pending_data["redirect_uri_provided_explicitly"],
            "scopes": pending_data["scopes"],
            "resource": pending_data.get("resource"),
            "subject": usuario,
        },
        _CODE_TTL,
    )


class DocsOAuthProvider:
    """Implementa o protocolo OAuthAuthorizationServerProvider do SDK `mcp`
    (duck-typed, sem herdar — é um Protocol, não impõe herança). Ver o
    docstring do módulo para o desenho geral (stateless, senha por pessoa)."""

    # -- Client (Dynamic Client Registration) --------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = _decode("client", client_id)
        if data is None:
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            redirect_uris=[AnyUrl(u) for u in data["redirect_uris"]],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Sem banco: o próprio client_id é um JWT que embute os redirect_uris
        # registrados — dá pra reconstruir tudo em get_client() só validando a
        # assinatura, sem consultar nada. client_info é mutado in-place: é o
        # mesmo objeto que o handler do SDK usa pra montar a resposta HTTP do
        # /register, então a troca de client_id aqui reflete na resposta.
        client_info.client_id = _encode(
            "client",
            {"redirect_uris": [str(u) for u in (client_info.redirect_uris or [])]},
            _CLIENT_TTL,
        )
        client_info.client_secret = None
        client_info.token_endpoint_auth_method = "none"

    # -- Authorize: redireciona pro /consent (nossa tela de senha) -----------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pending = _encode(
            "pending",
            {
                "client_id": client.client_id,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "code_challenge": params.code_challenge,
                "scopes": params.scopes or [],
                "state": params.state,
                "resource": params.resource,
            },
            _PENDING_TTL,
        )
        base = os.environ["MCP_PUBLIC_URL"].rstrip("/")
        return f"{base}/consent?pending={pending}"

    # -- Authorization code ---------------------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = _decode("code", authorization_code)
        if data is None or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=data["scopes"],
            expires_at=data["exp"],
            client_id=data["client_id"],
            code_challenge=data["code_challenge"],
            redirect_uri=AnyUrl(data["redirect_uri"]),
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            resource=data.get("resource"),
            subject=data.get("subject"),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return self._issue_tokens(client.client_id, authorization_code.scopes, authorization_code.subject)

    # -- Refresh token ---------------------------------------------------------

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        data = _decode("refresh", refresh_token)
        if data is None or data["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["exp"],
            subject=data.get("subject"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        return self._issue_tokens(client.client_id, scopes or refresh_token.scopes, refresh_token.subject)

    # -- Access token ------------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = _decode("access", token)
        if data is None:
            return None
        return AccessToken(
            token=token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["exp"],
            subject=data.get("subject"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Sem banco: não há como invalidar um JWT já emitido antes da sua
        # expiração natural. Aceitável dado o risco/escala (poucas pessoas,
        # senha compartilhada, TTLs curtos/moderados) — não implementado.
        return None

    def _issue_tokens(self, client_id: str, scopes: list[str], subject: str | None) -> OAuthToken:
        access = _encode("access", {"client_id": client_id, "scopes": scopes, "subject": subject}, _ACCESS_TTL)
        refresh = _encode("refresh", {"client_id": client_id, "scopes": scopes, "subject": subject}, _REFRESH_TTL)
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=_ACCESS_TTL,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )
