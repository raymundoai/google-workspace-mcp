"""
Edição de Google Docs via Docs API v1, um Doc por vez, no Google de cada pessoa.

Escopo: `documents`, `spreadsheets` e `drive` — os dois primeiros bastavam
enquanto o MCP só editava conteúdo de Doc/Sheet. `drive` completo entrou
depois, só quando ficou necessário (compartilhar, renomear/mover, comentar,
lixeira — ver `drive.py`): essas operações valem para arquivo que o CONECTOR
NATIVO criou, não este MCP, e `drive.file` só alcança arquivo que o próprio
app criou ou que o usuário selecionou por seletor explícito — nenhum dos dois
é o caso aqui. Confirmado contra a documentação do Google antes de escalar:
não existe escopo mais estreito que cubra `permissions.create` (compartilhar).

A autorização, os tokens e as credenciais deste módulo são compartilhados com
`sheets.py` e `drive.py` — mesma pessoa, mesmo refresh token, um único fluxo
de OAuth cobrindo os três escopos. Os dois módulos importam `_credentials` e
`EdicaoRecusada` daqui em vez de duplicar essa camada.

Fluxo de autorização (uma vez por pessoa), igual ao do MCP de certidões:
GET /docs/oauth/start?key=<DOCS_SETUP_KEY>&usuario=<rafael|jaime|...> redireciona
pro consentimento do Google e volta em /docs/oauth/callback, que troca o código
por um refresh token e o persiste (Secret Manager em produção).

Por que a edição não é só um replaceAllText solto: a API aplica a substituição
em TODAS as ocorrências, sem devolver nada antes de aplicar. Um "4%" trocado às
cegas acerta qualquer outro "4%" do documento. Então toda edição aqui passa por:
    1. documents.get      -> texto atual + revisionId
    2. contagem            -> cada trecho procurado tem que aparecer exatamente 1x
    3. documents.batchUpdate com writeControl.requiredRevisionId
O passo 3 falha se o documento mudou entre a leitura e a escrita, então ninguém
sobrescreve edição que um corretor fez no meio do caminho.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from typing import Any

import os as _os

# Este client OAuth é compartilhado com o MCP de certidões, que já pediu
# `drive.file` para as mesmas pessoas. Com `include_granted_scopes`, o Google
# devolve a UNIÃO dos escopos concedidos — pedimos `documents` e volta
# "drive.file documents". O oauthlib trata escopo diferente do pedido como
# erro e aborta a troca do código com "Scope has changed from ... to ...",
# derrubando o callback em Internal Server Error depois de a pessoa já ter
# aprovado no Google. Aqui a divergência é esperada e benigna: manter a
# concessão anterior é justamente o que preserva o acesso do outro MCP.
# Precisa vir antes de qualquer import de oauthlib.
_os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = [
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
TOKEN_URI = "https://oauth2.googleapis.com/token"
_STATE_TTL_SECONDS = 600


class DocsAuthError(Exception):
    """Refresh token ausente, inválido, revogado, ou setup/state inválido."""


class EdicaoRecusada(Exception):
    """A edição não foi aplicada porque não era segura. Nada mudou no documento."""


def _slug_usuario(usuario: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]", "", usuario.strip().lower())
    if not slug:
        raise DocsAuthError("Identificador de usuário inválido.")
    return slug


# ---------------------------------------------------------------------------
# OAuth do Google: autorização única por pessoa
# ---------------------------------------------------------------------------

def _setup_key() -> str:
    return os.environ.get("DOCS_SETUP_KEY", "")


def _sign_state(usuario: str, code_verifier: str) -> str:
    """Assina timestamp + usuario + code_verifier num único `state`, que o
    Google devolve inalterado no callback. É o que faz esses dois valores
    sobreviverem até lá sem estado em memória — o Cloud Run escala a zero."""
    ts = str(int(time.time()))
    payload = f"{ts}.{usuario}.{code_verifier}"
    sig = hmac.new(_setup_key().encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_state(state: str) -> tuple[str, str] | None:
    parts = state.split(".", 3)
    if len(parts) != 4:
        return None
    ts, usuario, code_verifier, sig = parts
    expected = hmac.new(
        _setup_key().encode(), f"{ts}.{usuario}.{code_verifier}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    if not ts.isdigit() or (time.time() - int(ts)) >= _STATE_TTL_SECONDS:
        return None
    return usuario, code_verifier


def _client_config() -> dict[str, Any]:
    return {
        "web": {
            "client_id": os.environ["DOCS_OAUTH_CLIENT_ID"],
            "client_secret": os.environ["DOCS_OAUTH_CLIENT_SECRET"],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": TOKEN_URI,
            "redirect_uris": [os.environ["DOCS_REDIRECT_URI"]],
        }
    }


def _oauth_flow() -> Flow:
    flow = Flow.from_client_config(_client_config(), scopes=SCOPES)
    flow.redirect_uri = os.environ["DOCS_REDIRECT_URI"]
    return flow


def build_authorization_url(setup_key: str, usuario: str) -> str:
    """Monta a URL de consentimento do Google para `usuario`. Exige a
    DOCS_SETUP_KEY para impedir que qualquer visitante da URL pública do Cloud
    Run substitua o refresh token guardado por essa pessoa pelo de outra conta."""
    if not _setup_key() or not hmac.compare_digest(setup_key, _setup_key()):
        raise DocsAuthError("Chave de configuração (key) ausente ou inválida.")
    usuario = _slug_usuario(usuario)
    code_verifier = secrets.token_urlsafe(64)
    flow = _oauth_flow()
    flow.code_verifier = code_verifier
    url, _state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        state=_sign_state(usuario, code_verifier),
    )
    return url


def exchange_code(code: str, state: str) -> tuple[str, str]:
    parsed = _verify_state(state)
    if parsed is None:
        raise DocsAuthError("State inválido ou expirado. Reinicie em /docs/oauth/start.")
    usuario, code_verifier = parsed
    flow = _oauth_flow()
    flow.code_verifier = code_verifier
    flow.fetch_token(code=code)
    refresh_token = flow.credentials.refresh_token
    if not refresh_token:
        raise DocsAuthError(
            "O Google não retornou refresh_token (provável reautorização sem revogar "
            "a anterior). Revogue em myaccount.google.com/permissions e tente de novo."
        )
    _save_refresh_token(usuario, refresh_token)
    return usuario, refresh_token


# ---------------------------------------------------------------------------
# Persistência do refresh token: um segredo por pessoa
# ---------------------------------------------------------------------------

def _secret_path(usuario: str) -> str | None:
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if not project:
        return None
    return f"projects/{project}/secrets/docs-refresh-token-{_slug_usuario(usuario)}"


def _save_refresh_token(usuario: str, token: str) -> None:
    secret_path = _secret_path(usuario)
    if not secret_path:
        print(
            f"[docs] Novo refresh token de '{usuario}' — copie para "
            f"DOCS_REFRESH_TOKEN_{usuario.upper()} no .env: {token}"
        )
        return
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    try:
        client.add_secret_version(
            request={"parent": secret_path, "payload": {"data": token.encode("utf-8")}}
        )
    except Exception as exc:
        raise DocsAuthError(
            f"Não consegui salvar o refresh token de '{usuario}': o segredo "
            f"{secret_path.split('/')[-1]} provavelmente ainda não existe no "
            "Secret Manager (gcloud secrets create ...)."
        ) from exc


def _load_refresh_token(usuario: str) -> str:
    env_token = os.environ.get(f"DOCS_REFRESH_TOKEN_{usuario.upper()}")
    if env_token:
        return env_token
    secret_path = _secret_path(usuario)
    faltando = DocsAuthError(
        f"Nenhum acesso ao Google Docs configurado para '{usuario}'. Acesse "
        f"/docs/oauth/start?usuario={usuario} para autorizar."
    )
    if not secret_path:
        raise faltando
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    try:
        response = client.access_secret_version(request={"name": f"{secret_path}/versions/latest"})
    except Exception as exc:
        raise faltando from exc
    return response.payload.data.decode("utf-8")


def _credentials(usuario: str) -> Credentials:
    creds = Credentials(
        token=None,
        refresh_token=_load_refresh_token(usuario),
        token_uri=TOKEN_URI,
        client_id=os.environ["DOCS_OAUTH_CLIENT_ID"],
        client_secret=os.environ["DOCS_OAUTH_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    try:
        creds.refresh(GoogleAuthRequest())
    except RefreshError as exc:
        raise DocsAuthError(
            f"Acesso ao Google Docs de '{usuario}' expirou ou foi revogado. Acesse "
            f"/docs/oauth/start?usuario={usuario} para reautorizar."
        ) from exc
    return creds


def _service(usuario: str):
    return build("docs", "v1", credentials=_credentials(usuario), cache_discovery=False)


# ---------------------------------------------------------------------------
# Leitura
# ---------------------------------------------------------------------------

def _corpo_com_indices(documento: dict[str, Any]) -> tuple[str, list[int]]:
    """Texto do CORPO (sem cabeçalho/rodapé) em paralelo com o índice absoluto
    de cada caractere no documento.

    Usado só por `formatar`: diferente de substituir texto, aplicar estilo
    exige um intervalo de posições (startIndex/endIndex) — a API não tem
    "ache e formate", só "ache e substitua" (replaceAllText) e "formate este
    intervalo" (updateTextStyle). Este é o meio de campo entre os dois: acha a
    posição de um trecho de texto para poder formatá-lo.

    Cabeçalho e rodapé ficam de fora de propósito: no parecer eles só têm
    logo, marca d'água e endereço fixo — nada que se formate por documento —
    e ficar fora evita lidar com segmentId, que a API usa para diferenciar
    essas áreas do corpo.
    """
    pedacos: list[str] = []
    indices: list[int] = []

    def emitir(start: int | None, conteudo: str) -> None:
        if start is None or not conteudo:
            return
        pedacos.append(conteudo)
        indices.extend(range(start, start + len(conteudo)))

    def percorrer(elementos: list[dict[str, Any]]) -> None:
        for el in elementos:
            if "paragraph" in el:
                for item in el["paragraph"].get("elements", []):
                    run = item.get("textRun")
                    if run:
                        emitir(item.get("startIndex"), run.get("content", ""))
            elif "table" in el:
                for linha in el["table"].get("tableRows", []):
                    for celula in linha.get("tableCells", []):
                        percorrer(celula.get("content", []))
            elif "tableOfContents" in el:
                percorrer(el["tableOfContents"].get("content", []))

    percorrer(documento.get("body", {}).get("content", []))
    return "".join(pedacos), indices


def _texto_do_corpo(documento: dict[str, Any]) -> str:
    """Concatena o texto do corpo, dos cabeçalhos, rodapés e tabelas. Serve para
    contar ocorrências antes de substituir — o replaceAllText da API também
    alcança tabelas, então a contagem precisa cobrir o mesmo terreno."""
    pedacos: list[str] = []

    def percorrer(elementos: list[dict[str, Any]]) -> None:
        for el in elementos:
            if "paragraph" in el:
                for item in el["paragraph"].get("elements", []):
                    conteudo = item.get("textRun", {}).get("content")
                    if conteudo:
                        pedacos.append(conteudo)
            elif "table" in el:
                for linha in el["table"].get("tableRows", []):
                    for celula in linha.get("tableCells", []):
                        percorrer(celula.get("content", []))
            elif "tableOfContents" in el:
                percorrer(el["tableOfContents"].get("content", []))

    percorrer(documento.get("body", {}).get("content", []))
    for colecao in ("headers", "footers"):
        for parte in documento.get(colecao, {}).values():
            percorrer(parte.get("content", []))
    return "".join(pedacos)


def ler(usuario: str, documento_id: str) -> tuple[str, str, str]:
    """Devolve (titulo, texto, revision_id) do documento."""
    try:
        doc = _service(usuario).documents().get(documentId=documento_id).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, documento_id) from exc
    return doc.get("title", ""), _texto_do_corpo(doc), doc.get("revisionId", "")


def _traduzir_http(exc: HttpError, documento_id: str) -> Exception:
    status = getattr(exc.resp, "status", None)
    if status == 404:
        return EdicaoRecusada(
            f"Documento {documento_id} não encontrado. Confirme o ID — ele vem da busca "
            "do conector do Google Drive. Vale lembrar que esta ferramenta só abre "
            "Documentos Google; um .docx ou PDF no Drive não serve."
        )
    if status == 403:
        return EdicaoRecusada(
            f"Sem permissão de edição no documento {documento_id}. Confirme que a conta "
            "autorizada é dona do arquivo ou tem acesso de editor."
        )
    return exc


# ---------------------------------------------------------------------------
# Escrita
# ---------------------------------------------------------------------------

def _paragrafos_vazios(documento: dict[str, Any]) -> list[tuple[int, int]]:
    """Parágrafos do corpo que não têm nada visível, em (início, fim).

    Vazio é só texto em branco. Parágrafo que carrega imagem, quebra de página
    ou qualquer outro elemento embutido NÃO conta — no parecer é justamente
    assim que a foto do imóvel e o bloco de assinatura aparecem, e apagá-los
    tiraria a imagem do documento.
    """
    vazios: list[tuple[int, int]] = []
    for el in documento.get("body", {}).get("content", []):
        par = el.get("paragraph")
        if not par or "startIndex" not in el:
            continue
        itens = par.get("elements", [])
        if any(k != "textRun" for item in itens for k in item if k not in ("startIndex", "endIndex")):
            continue  # tem imagem, quebra de página, etc.
        texto = "".join(i.get("textRun", {}).get("content", "") for i in itens)
        if texto.strip() == "":
            vazios.append((el["startIndex"], el["endIndex"]))
    return vazios


def remover_linhas_vazias(
    usuario: str,
    documento_id: str,
    maximo_consecutivas: int = 1,
) -> dict[str, Any]:
    """Colapsa sequências de linhas em branco no corpo do documento.

    Serve para a sobra que o `substituir` deixa: apagar o texto de um item de
    lista esvazia o parágrafo, mas a marca de parágrafo continua lá, e nenhuma
    substituição de texto alcança isso.

    `maximo_consecutivas` é quantas linhas em branco seguidas podem ficar. O
    padrão 1 preserva o espaçamento entre seções, que no parecer é intencional,
    e remove só o excedente.
    """
    if maximo_consecutivas < 0:
        raise EdicaoRecusada("maximo_consecutivas não pode ser negativo.")

    try:
        doc = _service(usuario).documents().get(documentId=documento_id).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, documento_id) from exc

    vazios = _paragrafos_vazios(doc)
    conteudo = doc.get("body", {}).get("content", [])
    fim_do_corpo = max((el.get("endIndex", 0) for el in conteudo), default=0)

    # Agrupa os vazios em sequências contíguas e marca para remoção o que passa
    # do limite dentro de cada sequência.
    remover: list[tuple[int, int]] = []
    sequencia: list[tuple[int, int]] = []
    for atual in vazios + [(-1, -1)]:
        if sequencia and atual[0] == sequencia[-1][1]:
            sequencia.append(atual)
            continue
        if len(sequencia) > maximo_consecutivas:
            remover.extend(sequencia[maximo_consecutivas:])
        sequencia = [atual] if atual[0] != -1 else []

    # A última marca de parágrafo do corpo não pode ser apagada: a API recusa.
    remover = [(i, f) for i, f in remover if f < fim_do_corpo]

    if not remover:
        return {
            "documento_id": documento_id,
            "linhas_removidas": 0,
            "observacao": "Não havia sequência de linhas em branco acima do limite.",
        }

    # De trás para frente: cada remoção desloca os índices seguintes.
    requests = [
        {"deleteContentRange": {"range": {"startIndex": i, "endIndex": f}}}
        for i, f in sorted(remover, reverse=True)
    ]
    try:
        _service(usuario).documents().batchUpdate(
            documentId=documento_id,
            body={"requests": requests,
                  "writeControl": {"requiredRevisionId": doc.get("revisionId", "")}},
        ).execute()
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 400 and "revision" in str(exc).lower():
            raise EdicaoRecusada(
                "O documento mudou enquanto eu preparava a limpeza. Nada foi alterado."
            ) from exc
        raise _traduzir_http(exc, documento_id) from exc

    return {
        "documento": doc.get("title", ""),
        "documento_id": documento_id,
        "linhas_removidas": len(remover),
        "link": f"https://docs.google.com/document/d/{documento_id}/edit",
    }


# Tons de marcador, não cor de tinta sólida — o texto por baixo continua
# legível, que é como destaque de revisão de contrato costuma ser usado.
CORES_MARCA_TEXTO: dict[str, tuple[float, float, float]] = {
    "amarelo": (1.0, 1.0, 0.0),
    "verde": (0.72, 0.93, 0.60),
    "azul": (0.68, 0.87, 1.0),
    "rosa": (1.0, 0.75, 0.85),
    "laranja": (1.0, 0.78, 0.42),
    "cinza": (0.85, 0.85, 0.85),
}
_LIMPAR_COR = {"nenhuma", "remover", "limpar", "sem cor", "padrão", "padrao", ""}


def _cor_de_marca_texto(nome: str) -> dict[str, Any]:
    chave = nome.strip().lower()
    if chave in _LIMPAR_COR:
        return {}  # OptionalColor vazio = remove o destaque, volta ao padrão
    if chave not in CORES_MARCA_TEXTO:
        raise EdicaoRecusada(
            f'Cor de marca-texto "{nome}" não reconhecida. Use uma destas: '
            + ", ".join(sorted(CORES_MARCA_TEXTO))
            + ', ou "nenhuma" para remover um destaque já aplicado.'
        )
    r, g, b = CORES_MARCA_TEXTO[chave]
    return {"color": {"rgbColor": {"red": r, "green": g, "blue": b}}}


# Paleta sólida para cor de FONTE — diferente de CORES_MARCA_TEXTO (tons
# suaves de marcador). Compartilhada com `sheets.formatar_celulas`, que
# importa `_cor_rgb` daqui: as duas ferramentas usam o mesmo vocabulário de
# cor (account owner já aprendeu esses nomes no Sheets), e uma paleta só evita as
# duas divergirem com o tempo.
_CORES_NOMEADAS: dict[str, tuple[float, float, float]] = {
    "preto": (0.0, 0.0, 0.0),
    "branco": (1.0, 1.0, 1.0),
    "cinza": (0.6, 0.6, 0.6),
    "vermelho": (0.8, 0.1, 0.1),
    "verde": (0.15, 0.55, 0.25),
    "azul": (0.1, 0.4, 0.8),
    "amarelo": (1.0, 0.85, 0.0),
    "laranja": (1.0, 0.6, 0.0),
    "rosa": (0.9, 0.4, 0.6),
    "roxo": (0.5, 0.2, 0.7),
}


def _cor_rgb(valor: str) -> dict[str, float]:
    """Nome (`_CORES_NOMEADAS`) ou hex "#RRGGBB"/"RRGGBB" -> {red,green,blue} 0–1."""
    chave = valor.strip().lower()
    if chave in _CORES_NOMEADAS:
        r, g, b = _CORES_NOMEADAS[chave]
        return {"red": r, "green": g, "blue": b}
    m = re.match(r"^#?([0-9a-fA-F]{6})$", valor.strip())
    if m:
        h = m.group(1)
        return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}
    raise EdicaoRecusada(
        f'Cor "{valor}" não reconhecida. Use um nome ({", ".join(_CORES_NOMEADAS)}) ou hex "#RRGGBB".'
    )


def _cor_de_texto(nome: str) -> dict[str, Any]:
    """Igual a `_cor_de_marca_texto`, mas cor sólida (`_cor_rgb`) em vez da
    paleta suave de destaque — é o que `foregroundColor` do TextStyle espera."""
    chave = nome.strip().lower()
    if chave in _LIMPAR_COR:
        return {}  # OptionalColor vazio = volta à cor padrão do texto
    return {"color": {"rgbColor": _cor_rgb(nome)}}


_LIMPAR_LINK = {"nenhum", "nenhuma", "remover", "limpar", ""}


def formatar(
    usuario: str,
    documento_id: str,
    trecho: str,
    negrito: bool | None = None,
    italico: bool | None = None,
    sublinhado: bool | None = None,
    tachado: bool | None = None,
    marca_texto: str | None = None,
    cor_fonte: str | None = None,
    tamanho_fonte: int | None = None,
    link: str | None = None,
) -> dict[str, Any]:
    """Aplica ou remove negrito, itálico, sublinhado, tachado, marca-texto,
    cor da fonte, tamanho da fonte e/ou hiperlink num trecho único do CORPO
    do documento.

    Cada parâmetro None não é alterado; negrito/italico/sublinhado/tachado
    ligam (True) ou desligam (False) explicitamente. marca_texto é um nome de
    CORES_MARCA_TEXTO (tons suaves de marcador); cor_fonte é um nome de
    `_CORES_NOMEADAS` (cor sólida, mesma paleta de `formatar_celulas` no
    Sheets) ou hex "#RRGGBB". Os dois aceitam "nenhuma"/"remover"/"limpar"
    para voltar ao padrão. `link` recebe uma URL para transformar o trecho em
    hiperlink, ou "nenhum"/"remover"/"limpar" para tirar um link já aplicado
    — não muda o texto visível, só o destino.

    Aplicar `link` deixa o trecho automaticamente azul e sublinhado — mesmo
    comportamento nativo do Docs quando um humano cola um link, confirmado
    contra a API real (o Google aplica isso sozinho, não é este código). Para
    um link sem esse estilo padrão, informe `cor_fonte`/`sublinhado` na mesma
    chamada para sobrepor. Remover o link reverte o estilo auto-aplicado
    junto.

    Mesma trava de `substituir`: o trecho precisa aparecer exatamente uma vez.
    Diferente de `substituir`, a posição do trecho tem que ser calculada aqui
    (ver `_corpo_com_indices`) porque `updateTextStyle` exige um intervalo, não
    aceita texto — e um trecho que atravessa um elemento não textual (imagem,
    por exemplo) não forma um intervalo contíguo formatável como bloco só.
    """
    campos: list[str] = []
    text_style: dict[str, Any] = {}
    if negrito is not None:
        text_style["bold"] = negrito
        campos.append("bold")
    if italico is not None:
        text_style["italic"] = italico
        campos.append("italic")
    if sublinhado is not None:
        text_style["underline"] = sublinhado
        campos.append("underline")
    if tachado is not None:
        text_style["strikethrough"] = tachado
        campos.append("strikethrough")
    if marca_texto is not None:
        text_style["backgroundColor"] = _cor_de_marca_texto(marca_texto)
        campos.append("backgroundColor")
    if cor_fonte is not None:
        text_style["foregroundColor"] = _cor_de_texto(cor_fonte)
        campos.append("foregroundColor")
    if tamanho_fonte is not None:
        if tamanho_fonte <= 0:
            raise EdicaoRecusada("tamanho_fonte precisa ser maior que zero.")
        text_style["fontSize"] = {"magnitude": tamanho_fonte, "unit": "PT"}
        campos.append("fontSize")
    if link is not None:
        campos.append("link")
        # Limpar um link é DIFERENTE de limpar cor/marca-texto: a API recusa
        # um Link vazio ("{}") com "Links must include at least one type" --
        # achado contra a API real, não estava documentado. O jeito que
        # funciona é omitir a chave "link" do textStyle por completo, mas
        # ainda assim listar "link" no fields mask (aí a API entende que o
        # campo foi citado sem valor = volta ao padrão, sem link).
        if link.strip().lower() not in _LIMPAR_LINK:
            text_style["link"] = {"url": link}
    if not campos:
        raise EdicaoRecusada(
            "Informe ao menos um: negrito, italico, sublinhado, tachado, "
            "marca_texto, cor_fonte, tamanho_fonte ou link."
        )

    try:
        doc = _service(usuario).documents().get(documentId=documento_id).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, documento_id) from exc

    texto, indices = _corpo_com_indices(doc)
    n = texto.count(trecho)
    if n != 1:
        raise EdicaoRecusada(
            f'Esperava encontrar "{trecho}" exatamente uma vez no corpo do documento '
            f"e encontrei {n}. Nada foi alterado. "
            + (
                "Confira se o trecho existe e está no corpo (cabeçalho e rodapé não "
                "são suportados)."
                if n == 0
                else "Inclua mais texto ao redor para tornar o trecho único."
            )
        )

    pos = texto.find(trecho)
    fim = pos + len(trecho)
    doc_start = indices[pos]
    doc_end = indices[fim - 1] + 1
    contiguo = all(indices[pos + k] == doc_start + k for k in range(len(trecho)))
    if not contiguo or (doc_end - doc_start) != len(trecho):
        raise EdicaoRecusada(
            f'O trecho "{trecho}" atravessa uma imagem, tabela ou outro elemento não '
            "textual e não forma um intervalo formatável como bloco só. Formate um "
            "trecho menor, de cada lado."
        )

    request = {
        "updateTextStyle": {
            "range": {"startIndex": doc_start, "endIndex": doc_end},
            "textStyle": text_style,
            "fields": ",".join(campos),
        }
    }
    try:
        _service(usuario).documents().batchUpdate(
            documentId=documento_id,
            body={
                "requests": [request],
                "writeControl": {"requiredRevisionId": doc.get("revisionId", "")},
            },
        ).execute()
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 400 and "revision" in str(exc).lower():
            raise EdicaoRecusada(
                "O documento foi alterado por outra pessoa enquanto eu preparava a "
                "formatação. Nada foi aplicado."
            ) from exc
        raise _traduzir_http(exc, documento_id) from exc

    # Reporta o valor "amigável" que quem chamou passou (nome da cor, pt,
    # url) em vez do dict cru que foi pro Google — mais fácil de conferir.
    amigavel = {
        "backgroundColor": marca_texto,
        "foregroundColor": cor_fonte,
        "fontSize": tamanho_fonte,
        "link": link,
    }
    return {
        "documento": doc.get("title", ""),
        "documento_id": documento_id,
        "trecho": trecho,
        "aplicado": {c: amigavel.get(c, text_style.get(c)) for c in campos},
        "link": f"https://docs.google.com/document/d/{documento_id}/edit",
    }


def inserir(
    usuario: str,
    documento_id: str,
    ancora: str,
    texto: str,
    posicao: str = "depois",
) -> dict[str, Any]:
    """Insere texto novo no corpo do documento, ancorado num trecho já existente.

    Diferente de `substituir` (troca um trecho por outro) e `formatar` (estiliza
    um trecho existente), esta função ACRESCENTA conteúdo sem apagar nada. Era a
    lacuna que faltava: quando o pedido é "acrescenta X" e não existe nenhum
    trecho velho para servir de alvo de substituição, a única saída disponível
    virava gerar o documento do zero — o que produz um Doc NOVO em vez de editar
    o original. Foi o que aconteceu quando o account owner pediu para acrescentar links
    de concorrentes num parecer que já estava pronto no Drive.

    `posicao`:
      - "depois" (padrão): insere logo após o fim do trecho-âncora.
      - "antes": insere logo antes do início do trecho-âncora.

    Para abrir um parágrafo novo em vez de emendar no mesmo, inclua a quebra de
    linha em `texto` — por exemplo `"\\nNovo item: ..."` para depois de um
    parágrafo, ou `"Novo item: ...\\n"` para antes de um (empurrando-o pra
    baixo).

    Mesma trava de `substituir`/`formatar`: `ancora` precisa aparecer
    exatamente uma vez no CORPO do documento (cabeçalho e rodapé não são
    suportados). Zero ou mais de uma ocorrência: nada é inserido.

    Diferente de `formatar`, não exige que `ancora` seja um intervalo contíguo
    — a inserção só precisa de UM índice-limite (o início ou o fim do trecho),
    não do intervalo inteiro, então um trecho que atravesse uma imagem ainda
    assim ancora normalmente.
    """
    if not texto:
        raise EdicaoRecusada("Nada para inserir: texto vazio.")
    if posicao not in ("antes", "depois"):
        raise EdicaoRecusada('posicao precisa ser "antes" ou "depois".')

    try:
        doc = _service(usuario).documents().get(documentId=documento_id).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, documento_id) from exc

    corpo, indices = _corpo_com_indices(doc)
    n = corpo.count(ancora)
    if n != 1:
        raise EdicaoRecusada(
            f'Esperava encontrar "{ancora}" exatamente uma vez no corpo do documento '
            f"e encontrei {n}. Nada foi inserido. "
            + (
                "Confira se o trecho existe e está no corpo (cabeçalho e rodapé não "
                "são suportados)."
                if n == 0
                else "Inclua mais texto ao redor para tornar a âncora única."
            )
        )

    pos = corpo.find(ancora)
    fim = pos + len(ancora)
    indice_insercao = indices[pos] if posicao == "antes" else indices[fim - 1] + 1

    request = {"insertText": {"location": {"index": indice_insercao}, "text": texto}}
    try:
        _service(usuario).documents().batchUpdate(
            documentId=documento_id,
            body={
                "requests": [request],
                "writeControl": {"requiredRevisionId": doc.get("revisionId", "")},
            },
        ).execute()
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 400 and "revision" in str(exc).lower():
            raise EdicaoRecusada(
                "O documento foi alterado por outra pessoa enquanto eu preparava a "
                "inserção. Nada foi aplicado."
            ) from exc
        raise _traduzir_http(exc, documento_id) from exc

    return {
        "documento": doc.get("title", ""),
        "documento_id": documento_id,
        "ancora": ancora,
        "posicao": posicao,
        "texto_inserido": texto,
        "link": f"https://docs.google.com/document/d/{documento_id}/edit",
    }


def substituir(
    usuario: str,
    documento_id: str,
    pares: list[tuple[str, str]],
    ignorar_maiusculas: bool = False,
) -> dict[str, Any]:
    """Aplica substituições de texto, tudo ou nada.

    Cada trecho procurado tem que aparecer EXATAMENTE UMA VEZ. Zero significa
    que o texto mudou ou nunca existiu; mais de uma significa que a substituição
    acertaria trechos não pretendidos. Nos dois casos nada é aplicado, e a
    contagem volta para quem chamou reformular com mais contexto.
    """
    if not pares:
        raise EdicaoRecusada("Nenhuma substituição informada.")

    titulo, texto, revision_id = ler(usuario, documento_id)

    alvo = texto.lower() if ignorar_maiusculas else texto
    contagens = {
        de: alvo.count(de.lower() if ignorar_maiusculas else de) for de, _ in pares
    }
    problemas = {de: n for de, n in contagens.items() if n != 1}
    if problemas:
        raise EdicaoRecusada(
            "Nenhuma alteração foi feita. Cada trecho precisa aparecer exatamente uma "
            "vez no documento, e estes não aparecem:\n"
            + "\n".join(
                f"  {n} ocorrência(s): {de!r}"
                + ("  -> não encontrado; confira o texto atual" if n == 0
                   else "  -> ambíguo; inclua mais contexto ao redor")
                for de, n in problemas.items()
            )
        )

    for de, para in pares:
        if de == para:
            raise EdicaoRecusada(f"Substituição sem efeito (de == para): {de!r}")

    requests = [
        {
            "replaceAllText": {
                "containsText": {"text": de, "matchCase": not ignorar_maiusculas},
                "replaceText": para,
            }
        }
        for de, para in pares
    ]

    try:
        resposta = (
            _service(usuario)
            .documents()
            .batchUpdate(
                documentId=documento_id,
                body={
                    "requests": requests,
                    # Falha se o documento mudou desde a leitura, em vez de
                    # sobrescrever a edição de um corretor no meio do caminho.
                    "writeControl": {"requiredRevisionId": revision_id},
                },
            )
            .execute()
        )
    except HttpError as exc:
        if getattr(exc.resp, "status", None) == 400 and "revision" in str(exc).lower():
            raise EdicaoRecusada(
                "O documento foi alterado por outra pessoa enquanto eu preparava a edição. "
                "Nada foi aplicado. Leia o conteúdo atual e refaça o pedido."
            ) from exc
        raise _traduzir_http(exc, documento_id) from exc

    aplicadas = [
        r.get("replaceAllText", {}).get("occurrencesChanged", 0)
        for r in resposta.get("replies", [])
    ]
    return {
        "documento": titulo,
        "documento_id": documento_id,
        "substituicoes": [
            {"de": de, "para": para, "ocorrencias": n}
            for (de, para), n in zip(pares, aplicadas)
        ],
        "link": f"https://docs.google.com/document/d/{documento_id}/edit",
    }
