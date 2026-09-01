"""
Operações de Google Drive que não são específicas de Docs nem Sheets:
compartilhar, renomear/mover e comentar um arquivo, e mandar pra lixeira.

Reaproveita a autenticação de `google_docs.py` (mesma pessoa, mesmo refresh
token, mesmo client OAuth). Diferente de `sheets.py`, este módulo PRECISOU de
escopo novo — `drive` completo, não `drive.file` — porque os arquivos que ele
opera (pareceres, contratos) foram criados pelo conector nativo do Claude, um
app OAuth diferente deste. `drive.file` só alcança arquivo que o PRÓPRIO app
criou ou que o usuário selecionou por um seletor explícito; nenhum dos dois é
o caso aqui. Confirmado contra a documentação do Google antes de escrever
qualquer código: `permissions.create` (compartilhar) explicitamente não é
coberto por `drive.metadata`.

Por ser o escopo mais amplo já concedido neste projeto, as quatro funções
seguem um princípio comum: preferir a operação reversível. Excluir não chama
`files.delete` (permanente, sem lixeira) — chama `files.update(trashed=true)`,
recuperável por cerca de 30 dias — e exige `confirmar=True` explícito, para
que a decisão de excluir não aconteça por inferência de quem chama.
"""

from __future__ import annotations

from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .google_docs import EdicaoRecusada, _credentials

_PAPEIS = {"leitor": "reader", "comentarista": "commenter", "editor": "writer"}
_ORDEM_PAPEL = {"reader": 0, "commenter": 1, "writer": 2, "owner": 3}


def _service(usuario: str):
    return build("drive", "v3", credentials=_credentials(usuario), cache_discovery=False)


def _traduzir_http(exc: HttpError, file_id: str) -> Exception:
    status = getattr(exc.resp, "status", None)
    if status == 404:
        return EdicaoRecusada(
            f"Arquivo {file_id} não encontrado. Confirme o ID — ele vem da busca do "
            "conector do Google Drive."
        )
    if status == 403:
        return EdicaoRecusada(
            f"Sem permissão para essa ação no arquivo {file_id}. Confirme que a conta "
            "autorizada é dona do arquivo ou tem acesso de editor."
        )
    if status == 400:
        return EdicaoRecusada(f"O Google recusou a operação no arquivo {file_id}: {exc}")
    return exc


def compartilhar(
    usuario: str,
    file_id: str,
    email: str,
    papel: str = "leitor",
    mensagem: str | None = None,
    notificar: bool = True,
) -> dict[str, Any]:
    """Dá acesso a um arquivo para um e-mail. `papel`: leitor, comentarista ou
    editor — padrão leitor, o suficiente para entregar um parecer pronto sem
    dar direito de editar.

    Lê as permissões existentes antes de conceder: se a pessoa já tem esse
    papel ou um mais alto, não duplica a concessão — só informa o que já
    havia. Google permite permissões duplicadas para o mesmo e-mail; esta
    checagem existe para não sujar a lista de compartilhamento a cada chamada.
    """
    if papel not in _PAPEIS:
        raise EdicaoRecusada(
            f'Papel "{papel}" inválido. Use: {", ".join(_PAPEIS)}.'
        )
    role = _PAPEIS[papel]
    service = _service(usuario)

    try:
        existentes = (
            service.permissions()
            .list(fileId=file_id, fields="permissions(id,type,role,emailAddress)")
            .execute()
        )
    except HttpError as exc:
        raise _traduzir_http(exc, file_id) from exc

    for p in existentes.get("permissions", []):
        if p.get("type") == "user" and p.get("emailAddress", "").lower() == email.lower():
            if _ORDEM_PAPEL.get(p.get("role", ""), -1) >= _ORDEM_PAPEL.get(role, -1):
                return {
                    "ja_compartilhado": True,
                    "email": email,
                    "papel_atual": p.get("role"),
                    "file_id": file_id,
                }

    corpo = {"type": "user", "role": role, "emailAddress": email}
    kwargs: dict[str, Any] = {
        "fileId": file_id, "body": corpo,
        "sendNotificationEmail": notificar, "fields": "id,role,emailAddress",
    }
    if mensagem:
        kwargs["emailMessage"] = mensagem
    try:
        criado = service.permissions().create(**kwargs).execute()
    except HttpError as exc:
        # Descoberto contra a API real: o Google recusa com 400 quando o
        # e-mail não tem conta Google associada E notificar=False — ele exige
        # o convite por e-mail nesse caso, não dá pra compartilhar em silêncio
        # com alguém que ele não reconhece.
        if getattr(exc.resp, "status", None) == 400 and not notificar:
            raise EdicaoRecusada(
                f'O Google recusou compartilhar com "{email}" sem notificar (notificar=False). '
                "Isso costuma acontecer quando o e-mail não tem conta Google associada — nesse "
                "caso o Google exige enviar o convite. Chame de novo com notificar=true, ou "
                "confirme o e-mail certo com o usuário."
            ) from exc
        raise _traduzir_http(exc, file_id) from exc

    # O Google aceita silenciosamente compartilhar um arquivo com o próprio
    # dono: não cria permissão nova, só devolve a permissão de owner já
    # existente — sem erro, sem aviso. Sem esta checagem, "compartilhado: true"
    # sairia mesmo quando nada mudou. Detectado testando contra a API real,
    # não hipótese: aconteceu na primeira rodada de teste deste módulo.
    if criado.get("emailAddress", "").lower() != email.lower() or criado.get("role") != role:
        raise EdicaoRecusada(
            f'O Google não criou a permissão pedida — devolveu {criado.get("role")!r} '
            f'para {criado.get("emailAddress")!r} em vez de {role!r} para {email!r}. Caso '
            "comum: compartilhar um arquivo com o e-mail do próprio dono não tem efeito."
        )

    return {
        "compartilhado": True,
        "email": email,
        "papel": papel,
        "permission_id": criado.get("id"),
        "link": f"https://drive.google.com/file/d/{file_id}/view",
    }


def renomear_mover(
    usuario: str,
    file_id: str,
    novo_nome: str | None = None,
    nova_pasta_id: str | None = None,
) -> dict[str, Any]:
    """Renomeia e/ou move um arquivo. Informe pelo menos um dos dois.

    Ao mover, lê a pasta atual primeiro e a remove dos parents ao adicionar a
    nova — sem isso o arquivo ficaria visível nas duas pastas ao mesmo tempo,
    que é o comportamento padrão (aditivo) da API do Drive para `addParents`.
    """
    if not novo_nome and not nova_pasta_id:
        raise EdicaoRecusada("Informe novo_nome, nova_pasta_id, ou os dois.")

    service = _service(usuario)
    kwargs: dict[str, Any] = {"fileId": file_id, "fields": "id,name,parents,webViewLink"}
    corpo: dict[str, Any] = {}
    if novo_nome:
        corpo["name"] = novo_nome
    if nova_pasta_id:
        try:
            atual = service.files().get(fileId=file_id, fields="parents").execute()
        except HttpError as exc:
            raise _traduzir_http(exc, file_id) from exc
        pastas_atuais = ",".join(atual.get("parents", []))
        kwargs["addParents"] = nova_pasta_id
        if pastas_atuais:
            kwargs["removeParents"] = pastas_atuais
    kwargs["body"] = corpo

    try:
        atualizado = service.files().update(**kwargs).execute()
    except HttpError as exc:
        raise _traduzir_http(exc, file_id) from exc

    return {
        "file_id": file_id,
        "nome": atualizado.get("name"),
        "pastas": atualizado.get("parents", []),
        "link": atualizado.get("webViewLink"),
    }


def comentar(
    usuario: str,
    file_id: str,
    texto: str = "",
    trecho_ancora: str | None = None,
    responder_a: str | None = None,
    resolver: bool = False,
) -> dict[str, Any]:
    """Cria um comentário, responde a um existente, ou resolve uma thread.

    Comentários criados pela API podem aparecer como NÃO ANCORADOS na tela do
    Google Docs/Sheets — limitação documentada do Google, não bug daqui. Por
    isso, ao criar um comentário novo (não resposta), passe `trecho_ancora`
    com o texto exato do documento a que o comentário se refere sempre que
    houver um — sem isso, quem ler o comentário não tem como saber a que
    parte do documento ele aponta.

    Para responder ou resolver, passe `responder_a` com o ID do comentário
    (obtido lendo o documento com `includeComments=true` no conector nativo
    do Drive). `resolver=True` marca a thread como resolvida.
    """
    if not texto and not resolver:
        raise EdicaoRecusada("Informe o texto do comentário (ou resolver=True para só resolver).")

    service = _service(usuario)
    try:
        if responder_a:
            corpo: dict[str, Any] = {"content": texto}
            if resolver:
                corpo["action"] = "resolve"
            criado = (
                service.replies()
                .create(fileId=file_id, commentId=responder_a, body=corpo, fields="id,content,action")
                .execute()
            )
            return {
                "tipo": "resolvido" if resolver else "resposta",
                "comentario_id": responder_a,
                "resposta_id": criado.get("id"),
            }
        corpo = {"content": texto}
        if trecho_ancora:
            corpo["quotedFileContent"] = {"value": trecho_ancora}
        criado = (
            service.comments()
            .create(fileId=file_id, body=corpo, fields="id,content,quotedFileContent")
            .execute()
        )
        return {
            "tipo": "comentario",
            "comentario_id": criado.get("id"),
            "ancorado": bool(trecho_ancora),
        }
    except HttpError as exc:
        raise _traduzir_http(exc, file_id) from exc


def mover_para_lixeira(usuario: str, file_id: str, confirmar: bool = False) -> dict[str, Any]:
    """Move um arquivo para a lixeira do Drive — recuperável por cerca de 30
    dias, NÃO é exclusão permanente (que exigiria `files.delete`, deliberada-
    mente não implementada aqui).

    `confirmar=True` é obrigatório. Sem ele, recusa e não move nada — a
    intenção é que quem chama tenha confirmado com o usuário antes desta
    chamada, não que a confirmação vire só mais um parâmetro a preencher.
    """
    if not confirmar:
        raise EdicaoRecusada(
            "Nada foi movido. Confirme com o usuário que ele realmente quer excluir este "
            "arquivo antes de chamar de novo com confirmar=true. O arquivo vai para a "
            "lixeira do Drive (recuperável por cerca de 30 dias), não é apagado na hora."
        )
    service = _service(usuario)
    try:
        atual = (
            service.files()
            .update(fileId=file_id, body={"trashed": True}, fields="id,name,trashed")
            .execute()
        )
    except HttpError as exc:
        raise _traduzir_http(exc, file_id) from exc

    return {
        "file_id": file_id,
        "nome": atual.get("name"),
        "na_lixeira": bool(atual.get("trashed")),
        "recuperar_em": "https://drive.google.com/drive/trash",
    }
